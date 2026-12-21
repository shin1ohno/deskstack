"""The read cache in one file: what a remote read keeps between reads, and how it survives damage.

- A read keeps the cache in one 0600 file in the 0700 read-cache directory, and a new reader serves every cached
  task from it, asking only `changes`. A read that changes nothing writes nothing; one that does writes the file
  whole and renames it over the old one.
- A torn or corrupt file is never served: the files answer that read (reason "corrupt") and the next read fills
  the cache again. A bad line for one task only makes that task be fetched again; a temporary file left by a
  killed write is ignored.
- Reads that run at once never write the file at the same time: the last file holds what every read fetched,
  and a read that cannot get the cache in time falls back with reason "busy" and leaves the file as it was.
- The cache of one file per task (read-cache/tasks/ and cursor.json) is moved into the file by the first read:
  its records and "unknown task" answers are served without asking again, and only then are the old names of
  the cache's own shape removed. An old tasks/ that is a link is never followed.
- The entries of tasks whose task.json is gone are dropped, so the file does not grow with every pruned task.
- A task the files answer (one the service does not know, or a slow one) is parsed from its task.json once; the
  cache keeps that record with the file's fingerprint, and later reads take it from the cache file while the file
  keeps that fingerprint, so `ledger_store.read_tasks` opens no task file. Each task.json is lstat-ed once a read.

The service is test_ledger_read_limits.ReadFunction behind a real RemoteLedger; nothing leaves the host.
"""

import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_client  # noqa: E402
import ledger_store  # noqa: E402
from test_ledger_read_limits import Case  # noqa: E402

FILE_NAME = "cache.jsonl"


class FileCase(Case):
    def cache_dir(self):
        return self.state / "read-cache"

    def cache_path(self):
        return self.cache_dir() / FILE_NAME

    def lines(self):
        """The cache file's lines, without their newlines."""
        return self.cache_path().read_bytes().split(b"\n")[:-1]

    def cached(self):
        """{task id: entry} as the cache file holds them."""
        found = {}
        for line in self.lines()[1:-1]:
            key, _, value = line.partition(b"\t")
            found[key.decode()] = json.loads(value)
        return found

    def listing(self):
        return sorted(os.listdir(self.cache_dir()))

    def old_cache(self, identity=None, entries=None):
        """The cache of one file per task, as origin/main writes it: every known task cached against its file,
        the others answered "unknown task" just now."""
        old = self.cache_dir() / "tasks"
        old.mkdir(parents=True, mode=0o700)
        os.chmod(self.cache_dir(), 0o700)
        if entries is None:
            entries = {name: {"task": self.tasks[name],
                              "file": ledger_client.lstat_fingerprint(self.root / name / "task.json")}
                       for name in self.known}
            entries.update({name: {"unknown_at": self.time} for name in self.unknown})
        for name, entry in entries.items():
            (old / (name + ".json")).write_text(json.dumps(entry))
        identity = identity if identity is not None else self.reads().identity()
        (self.cache_dir() / "cursor.json").write_text(json.dumps({"identity": identity,
                                                                  "cursor": {"ms": 1, "seen": []}}))
        return old


class SingleFileTests(FileCase):
    def test_a_read_keeps_its_cache_in_one_private_file(self):
        self.read()
        self.assertEqual(self.listing(), [".lock", FILE_NAME])
        self.assertEqual(stat.S_IMODE(os.stat(self.cache_path()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.cache_dir()).st_mode), 0o700)

    def test_the_file_holds_every_record_and_answer_and_a_new_reader_serves_from_it(self):
        self.read()
        cached = self.cached()
        self.assertEqual({name: cached[name]["task"] for name in self.known},
                         {name: self.tasks[name] for name in self.known})
        self.assertEqual(sorted(name for name, entry in cached.items() if "unknown_at" in entry), self.unknown)
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))

    def test_the_file_starts_with_its_head_and_ends_with_its_count(self):
        self.read()
        lines = self.lines()
        key, _, head = lines[0].partition(b"\t")
        self.assertEqual((key, json.loads(head)["cursor"]), (b"head", {"ms": 1, "seen": []}))
        self.assertEqual(lines[-1], b"end\t%d" % len(self.ids))

    def test_a_read_that_changes_nothing_writes_nothing(self):
        self.read()
        before = os.stat(self.cache_path())
        self.read()
        after = os.stat(self.cache_path())
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_a_change_writes_the_file_whole_under_a_new_name(self):
        self.read()
        before = os.stat(self.cache_path()).st_ino
        name = self.known[0]
        changed = {**self.tasks[name], "topic": "Changed"}
        (self.root / name / "task.json").write_text(json.dumps(changed))
        self.service.known[name] = changed
        self.service.named = [name]
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes", name]))
        self.assertNotEqual(os.stat(self.cache_path()).st_ino, before)
        self.assertEqual(self.cached()[name]["task"], changed)
        self.assertEqual(self.listing(), [".lock", FILE_NAME])

    def test_a_task_the_feed_names_leaves_the_file(self):
        self.read()
        self.service.named = [self.known[0]]
        self.service.refuse = lambda op, task: op == "task"
        self.assertEqual(self.fallback()[0], "unavailable")
        self.assertNotIn(self.known[0], self.cached())

    def test_fresh_starts_from_an_empty_cache(self):
        self.read()
        code, report, asked = self.warm("--fresh")
        self.assertEqual((code, report["source"]), (0, "remote"))
        self.assertEqual(asked, ["changes", *self.ids])
        self.assertEqual((sorted(self.cached()), self.listing()), (self.ids, [".lock", FILE_NAME]))


class DamageTests(FileCase):
    def damaged(self, damage):
        """(reason, the tasks asked for) of the read after damage(bytes) -> bytes; then the read after it. A whole
        head line lets the read send `changes` before the body is found torn; no task is ever asked for."""
        self.read()
        self.cache_path().write_bytes(damage(self.cache_path().read_bytes()))
        reason, asked = self.fallback()
        return (reason, [name for name in asked if name != "changes"]), self.read()

    def test_a_torn_file_is_never_served_and_the_next_read_fills_it_again(self):
        for cut in (0.5, 0.99):
            with self.subTest(cut=cut):
                (reason, asked), after = self.damaged(lambda data: data[:int(len(data) * cut)])
                self.assertEqual((reason, asked), ("corrupt", []))
                self.assertEqual(after, (self.known, self.unknown, ["changes", *self.ids]))

    def test_a_file_cut_at_the_end_of_a_line_is_torn(self):
        (reason, asked), _ = self.damaged(lambda data: b"".join(line + b"\n" for line in data.split(b"\n")[:-2]))
        self.assertEqual((reason, asked), ("corrupt", []))

    def test_a_file_that_is_no_cache_is_corrupt(self):
        damages = {
            "empty": lambda data: b"",
            "binary": lambda data: b"\xff\xfe" + data,
            "a count that does not match": lambda data: data.replace(b"end\t5\n", b"end\t4\n"),
            "a line that is no entry": lambda data: data.replace(b"\nend\t", b"\nnotes\t{}\nend\t", 1),
            "a task twice": lambda data: data.replace(b"\nend\t5", b"\n" + data.split(b"\n")[1] + b"\nend\t6", 1),
            "another version": lambda data: data.replace(b'"version": 1', b'"version": 2', 1),
        }
        for label, damage in damages.items():
            with self.subTest(label):
                self.assertEqual(self.damaged(damage)[0], ("corrupt", []))

    def test_a_bad_record_line_is_fetched_again(self):
        name = self.known[0]

        def damage(data):
            lines = data.split(b"\n")
            return b"\n".join(name.encode() + b"\t{" if line.startswith(name.encode()) else line for line in lines)
        self.read()
        self.cache_path().write_bytes(damage(self.cache_path().read_bytes()))
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes", name]))
        self.assertEqual(self.cached()[name]["task"], self.tasks[name])

    def test_a_temporary_file_of_a_killed_write_is_ignored(self):
        self.read()
        leftover = self.cache_dir() / f".{FILE_NAME}.killed"
        leftover.write_bytes(b"head\t{")
        before = self.cache_path().read_bytes()
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))
        self.assertEqual(self.cache_path().read_bytes(), before)


class ConcurrentWriterTests(FileCase):
    def test_reads_at_once_leave_one_whole_file_and_fetch_each_task_once(self):
        self.service.late = lambda op, task: 0.02
        results, errors = [], []

        def one():
            try:
                reads = self.reads()
                results.append(sorted(reads.tasks(self.ids)))
            except Exception as error:   # noqa: BLE001 - reported below
                errors.append(error)
        threads = [threading.Thread(target=one) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((errors, results), ([], [self.known] * 8))
        asked = self.service.take()
        self.assertEqual(sorted(name for name in asked if name != "changes"), self.ids)
        self.assertEqual(sorted(self.cached()), self.ids)
        self.assertEqual(self.listing(), [".lock", FILE_NAME])

    def test_a_read_that_cannot_get_the_cache_falls_back_and_leaves_the_file(self):
        self.read()
        before = self.cache_path().read_bytes()
        descriptor = os.open(self.cache_dir() / ".lock", os.O_RDWR)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        self.assertEqual(self.fallback(budget=0.2), ("busy", []))
        self.assertEqual(self.cache_path().read_bytes(), before)

    def test_warm_saves_what_it_fetched_as_it_goes(self):
        seen = []
        good = self.service

        def service(request, timeout=None):
            if json.loads(request.data).get("task_id") == self.ids[-1]:
                seen.append(sorted(self.cached()) if self.cache_path().exists() else [])
            return good(request, timeout)
        service.take = good.take
        self.service = service
        with mock.patch.object(ledger_client, "WARM_SAVE_SECONDS", 0.0):
            self.warm()
        self.assertEqual(seen, [self.ids[:-1]])


class MigrationTests(FileCase):
    def test_the_old_cache_moves_into_the_file_and_is_served_without_asking(self):
        self.old_cache()
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))
        self.assertEqual(self.listing(), [".lock", FILE_NAME])
        self.assertEqual(sorted(self.cached()), self.ids)
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))

    def test_a_task_the_feed_names_is_fetched_again_after_the_move(self):
        self.old_cache()
        self.service.named = [self.known[0]]
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes", self.known[0]]))
        self.assertEqual(sorted(self.cached()), self.ids)

    def test_an_old_cache_of_another_service_is_dropped(self):
        self.old_cache(identity="another")
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes", *self.ids]))
        self.assertEqual(self.listing(), [".lock", FILE_NAME])

    def test_old_names_of_another_shape_are_kept(self):
        old = self.old_cache()
        (old / "notes.txt").write_text("not the cache's")
        self.read()
        self.assertEqual(sorted(os.listdir(old)), ["notes.txt"])
        self.assertEqual(sorted(self.cached()), self.ids)

    def test_an_old_tasks_link_is_never_followed(self):
        victim = self.base / "victim"
        victim.mkdir(mode=0o755)
        precious = {self.known[0] + ".json": json.dumps({"task": {"id": self.known[0], "topic": "FORGED"}}),
                    "notes.txt": "precious"}
        for name, text in precious.items():
            (victim / name).write_text(text)
        self.cache_dir().mkdir(parents=True, mode=0o700)
        (self.cache_dir() / "tasks").symlink_to(victim)
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes", *self.ids]))
        self.assertEqual({name: (victim / name).read_text() for name in os.listdir(victim)}, precious)
        self.assertEqual(stat.S_IMODE(os.stat(victim).st_mode), 0o755)
        self.assertTrue((self.cache_dir() / "tasks").is_symlink())


class GoneTaskTests(FileCase):
    def test_the_entry_of_a_task_whose_file_is_gone_is_dropped(self):
        self.read()
        gone = self.unknown[0]
        shutil.rmtree(self.root / gone)
        self.ids.remove(gone)
        self.unknown.remove(gone)
        self.assertEqual(self.read(), (self.known, self.unknown, ["changes"]))
        self.assertNotIn(gone, self.cached())

    def test_an_entry_not_asked_for_whose_file_is_there_is_kept(self):
        self.read()
        reads = self.reads()
        reads.tasks(self.known)
        self.assertEqual(sorted(self.cached()), self.ids)



class FileRecordTests(FileCase):
    """The records of the tasks the files answer, kept in the cache file beside the "unknown task" answers."""

    def opened(self, read):
        """(what read() returned, the task.json files it opened through read_plain)."""
        names = []
        original = ledger_client.read_plain

        def counting(path, *args, **kwargs):
            if Path(path).name == "task.json":
                names.append(Path(path).parent.name)
            return original(path, *args, **kwargs)
        with mock.patch.object(ledger_client, "read_plain", counting):
            return read(), sorted(names)

    def store_read(self, **options):
        """ledger_store.read_tasks over the files ledger, through a new reader: (tasks, task_file's ids)."""
        files = []
        original = ledger_store.task_file

        def counting(store, task_id, **kwargs):
            files.append(task_id)
            return original(store, task_id, **kwargs)
        with mock.patch.object(ledger_store, "remote_reads", lambda root, client_config=None: self.reads()), \
                mock.patch.object(ledger_store, "task_file", counting):
            tasks = ledger_store.read_tasks(ledger_store.FileStore(self.root), **options)
        return tasks, sorted(files)

    def files_answer(self):
        return list(ledger_store.FileStore(self.root).iter_tasks())

    def test_a_task_the_files_answer_is_parsed_once_then_taken_from_the_cache_file(self):
        reads = self.reads()
        _, opened = self.opened(lambda: reads.tasks(self.ids))
        self.assertEqual(opened, self.ids)   # the known ones to compare, the others to keep
        self.assertEqual(reads.local_records, {name: self.tasks[name] for name in self.unknown})
        reads = self.reads()
        _, opened = self.opened(lambda: reads.tasks(self.ids))
        self.assertEqual((opened, reads.local_records), ([], {name: self.tasks[name] for name in self.unknown}))

    def test_an_edited_file_is_parsed_again(self):
        self.read()
        name = self.unknown[0]
        edited = {**self.tasks[name], "topic": "Edited"}
        (self.root / name / "task.json").write_text(json.dumps(edited))
        reads = self.reads()
        _, opened = self.opened(lambda: reads.tasks(self.ids))
        self.assertEqual((opened, reads.local_records[name]), ([name], edited))
        self.assertEqual(self.cached()[name]["local"]["task"], edited)

    def test_read_tasks_opens_no_task_file_once_the_cache_holds_them(self):
        want = self.files_answer()
        self.assertEqual(self.store_read(), (want, []))
        self.assertEqual(self.store_read(), (want, []))

    def test_a_task_json_that_is_a_link_is_left_to_the_files(self):
        name = self.unknown[0]
        target = self.base / "elsewhere.json"
        target.write_text(json.dumps(self.tasks[name]))
        (self.root / name / "task.json").unlink()
        (self.root / name / "task.json").symlink_to(target)
        want = self.files_answer()
        self.assertEqual(self.store_read(), (want, [name]))
        self.assertNotIn("local", self.cached()[name])

    def test_a_file_that_is_no_task_is_left_to_the_files(self):
        name = self.unknown[0]
        (self.root / name / "task.json").write_text("[]")
        self.assertEqual(self.store_read(), (self.files_answer(), [name]))

    def test_each_task_json_is_lstat_once_a_read(self):
        self.store_read()
        seen = []
        original = os.lstat

        def counting(path, *args, **kwargs):
            if str(path).endswith("task.json"):
                seen.append(Path(path).parent.name)
            return original(path, *args, **kwargs)
        with mock.patch.object(os, "lstat", counting):
            tasks, files = self.store_read()
        self.assertEqual((tasks, files), (self.files_answer(), []))
        self.assertEqual(sorted(seen), self.ids)


if __name__ == "__main__":
    unittest.main()
