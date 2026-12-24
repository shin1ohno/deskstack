"""Blob offload (ledger design step M10) on both stores, with a negative control for every guard.

- The store contract runs against LocalBlobStore (the files-backed and work-mac store) and against
  RemoteBlobStore over the in-process service (ledger_client.open_inproc: blob_commit through the real
  lambda_handler, InprocS3 standing in for blob_prepare/blob_get and the bucket).
- Each refusal (corrupt, missing, oversize, path traversal, symlink) is shown twice: refused with the guard,
  and served or carried out once the guard is removed (patched out), so the case is evidence for that guard.
- C5 runs tasks.py end to end on each store: a check output, a worker report and the envelope's artifacts
  round-trip through blobs byte for byte, and every evidence row resolves; one removed blob fails C5.
- Without the "blobs" option, a blob reference is refused exactly as on main and nothing is recorded.
- Review fixes (task 8754156b931e4484): B2/S05 containment of `inbox.py blob` and of references
  (ContainmentTest), B1/S10/S10b the SQLite sweep keeping FILE#/BLOB# blobs (SqlitePruneTest), and N1/S08a an
  s3 store that cannot be opened degrading to recorded copy errors (UnavailableS3Test).

Set COS_LEDGER_EVIDENCE=<dir> to keep the C5 results and the guard table there.
"""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import ledger_client as client  # noqa: E402
import ledger_model as model  # noqa: E402
import ledger_store as store  # noqa: E402
import test_envelopes  # noqa: E402

TASKS = HERE / "tasks.py"
INBOX = HERE / "inbox.py"
PRUNE = HERE / "prune.py"
REGION = "ap-northeast-1"
URLS = {name: "https://" + name[0] * 32 + f".lambda-url.{REGION}.on.aws/" for name in ("control", "read", "work")}
ROLES = {name: f"arn:aws:iam::123456789012:role/cos-ledger-{name}" for name in ("controller", "reader", "worker")}
GUARDS = {}


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def evidence_dir():
    value = os.environ.get("COS_LEDGER_EVIDENCE")
    if not value:
        return None
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


def keep(name, data):
    where = evidence_dir()
    if where is not None:
        (where / name).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def personal_config(base, **extra):
    """A personal client config on the in-process transport, with s3 blobs."""
    config = {"schema": 1, "boundary": "personal", "backend": "files", "region": REGION, "urls": URLS,
              "roles": ROLES, "source_profile": "test", "session_name": "lab-dev", "transport": "inproc",
              "inproc_store": str(base / "service.sqlite3"), "inproc_bucket": str(base / "bucket"),
              "blobs": {"store": "s3"}}
    config.update(extra)
    return config


def outcome(action):
    """'refused' when action raises BlobError (or ValueError), else 'served'."""
    try:
        action()
    except (store.BlobError, ValueError):
        return "refused"
    return "served"


def record_guard(name, guarded, removed):
    GUARDS[name] = {"with_guard": guarded, "guard_removed": removed}


def tearDownModule():
    if GUARDS:
        keep("guards.json", GUARDS)


# ---------------------------------------------------------------------------------------------------------
# The store contract, on both stores

class StoreContract:
    LIMIT = 4096

    def make_store(self):
        raise NotImplementedError

    def object_path(self, digest):
        raise NotImplementedError

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="cos-blobs-")
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.blobs = self.make_store()

    def test_round_trip_is_byte_identical_and_idempotent(self):
        for data in (b"", b"text report\n", bytes(range(256)) * 3, "日本語のレポート\n".encode()):
            digest = self.blobs.put(data)
            self.assertEqual(digest, sha(data))
            self.assertEqual(self.blobs.get(digest), data)
            self.assertEqual(self.blobs.put(data), digest)
            self.assertTrue(self.blobs.exists(digest))

    def test_put_file_reads_the_file_bytes(self):
        source = self.base / "check-output.log"
        source.write_bytes(b"exit 0\n" * 10)
        self.assertEqual(self.blobs.get(self.blobs.put_file(source)), source.read_bytes())

    def test_a_missing_blob_is_refused(self):
        with self.assertRaises(store.BlobMissing):
            self.blobs.get(sha(b"never stored"))
        self.assertFalse(self.blobs.exists(sha(b"never stored")))

    def test_a_key_that_is_not_a_sha256_is_refused(self):
        for key in ("../../etc/passwd", "A" * 64, "0" * 63, sha(b"x") + "/", "", None):
            with self.assertRaises(store.BlobError):
                self.blobs.get(key)

    def test_a_corrupt_blob_is_refused_and_served_without_the_digest_guard(self):
        digest = self.blobs.put(b"original evidence")
        self.object_path(digest).write_bytes(b"tampered evidence")
        guarded = outcome(lambda: self.blobs.get(digest))
        with mock.patch.object(store, "blob_verified", lambda data, _sha: data):
            removed = outcome(lambda: self.blobs.get(digest))
            self.assertEqual(self.blobs.get(digest), b"tampered evidence")
        record_guard(f"{self.blobs.kind}: corrupt (hash mismatch)", guarded, removed)
        self.assertEqual((guarded, removed), ("refused", "served"))

    def test_an_oversize_blob_is_refused_on_both_sides_and_served_without_the_size_guard(self):
        with self.assertRaises(store.BlobError):
            self.blobs.put(b"x" * (self.LIMIT + 1))
        digest = self.blobs.put(b"small")
        big = b"y" * (self.LIMIT + 10)
        big_sha = sha(big)
        path = self.object_path(big_sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(big)
        self.plant_meta(big_sha, len(big))
        guarded = outcome(lambda: self.blobs.get(big_sha))
        # The size guard is the size check plus the bounded read; both are removed for the control.
        bounded = store._read_at_most
        with mock.patch.object(store, "blob_within_limit", lambda size, limit: None), \
                mock.patch.object(store, "_read_at_most", lambda fd, _count: bounded(fd, 1 << 30)), \
                mock.patch.object(client, "_read_limited", lambda r, _count: r.read()):
            removed = outcome(lambda: self.blobs.get(big_sha))
        record_guard(f"{self.blobs.kind}: oversize", guarded, removed)
        self.assertEqual((guarded, removed), ("refused", "served"))
        self.assertEqual(self.blobs.get(digest), b"small")

    def plant_meta(self, digest, size):
        """The service's record of a blob planted behind its back (s3 only)."""


class LocalStoreTest(StoreContract, unittest.TestCase):
    def make_store(self):
        return store.LocalBlobStore(self.base / "state" / "blobs", self.LIMIT)

    def object_path(self, digest):
        return self.blobs.location(digest)

    def test_objects_are_private_under_umask_022(self):
        old = os.umask(0o022)
        try:
            digest = self.blobs.put(b"private")
        finally:
            os.umask(old)
        path = self.blobs.location(digest)
        self.assertEqual(path, self.base / "state" / "blobs" / "sha256" / digest[:2] / digest)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, directory)

    def test_a_corrupt_copy_is_replaced_by_put(self):
        digest = self.blobs.put(b"good")
        self.blobs.location(digest).write_bytes(b"bad!")
        self.assertEqual(self.blobs.put(b"good"), digest)
        self.assertEqual(self.blobs.get(digest), b"good")

    def test_traversal_never_leaves_the_store_and_does_without_the_key_guard(self):
        victim = self.base / "victim.txt"
        victim.write_text("outside the store")
        self.blobs.put(b"seed")          # the store and one shard exist
        key = "../../victim.txt"    # from <store>/sha256/.. (the store itself): <base>/victim.txt
        self.assertEqual(outcome(lambda: self.blobs.remove(key)), "refused")
        self.assertTrue(victim.exists())
        with mock.patch.object(store, "blob_key", lambda value: value):
            self.blobs.remove(key)
        record_guard("local: path traversal (remove ../../victim.txt)",
                     "refused", "served" if not victim.exists() else "refused")
        self.assertFalse(victim.exists(), "the guard-free control must reach the file outside the store")

    def plant_link(self, data):
        """An object name that is a symlink to a file outside the store holding the right bytes."""
        outside = self.base / "outside.bin"
        outside.write_bytes(data)
        path = self.blobs.location(sha(data))
        self.blobs.put(b"seed")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(outside)
        return sha(data)

    def test_a_symlinked_object_is_refused_and_served_without_nofollow(self):
        digest = self.plant_link(b"linked evidence")
        guarded = outcome(lambda: self.blobs.get(digest))
        with mock.patch.object(store, "BLOB_FILE_FLAGS", store.BLOB_FILE_FLAGS & ~os.O_NOFOLLOW):
            removed = outcome(lambda: self.blobs.get(digest))
        record_guard("local: symlinked object", guarded, removed)
        self.assertEqual((guarded, removed), ("refused", "served"))

    def test_a_symlinked_shard_directory_is_refused_and_served_without_nofollow(self):
        data = b"evidence in a linked shard"
        digest = sha(data)
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / digest).write_bytes(data)
        self.blobs.put(b"seed")
        (self.blobs.dir / "sha256" / digest[:2]).symlink_to(elsewhere)
        guarded = outcome(lambda: self.blobs.get(digest))
        with mock.patch.object(store, "BLOB_DIR_FLAGS", store.BLOB_DIR_FLAGS & ~os.O_NOFOLLOW):
            removed = outcome(lambda: self.blobs.get(digest))
        record_guard("local: symlinked shard directory", guarded, removed)
        self.assertEqual((guarded, removed), ("refused", "served"))
        with self.assertRaises(store.BlobError):
            self.blobs.put(data)      # nor is a write let through the link

    def test_a_symlinked_store_directory_is_refused(self):
        real = self.base / "real-blobs"
        real.mkdir()
        (self.base / "linked").symlink_to(real)
        linked = store.LocalBlobStore(self.base / "linked", self.LIMIT)
        with self.assertRaises(ValueError):
            linked.put(b"data")
        self.assertEqual(list(real.iterdir()), [])

    def test_entries_list_blobs_and_strays_without_following_links(self):
        digest = self.blobs.put(b"listed")
        self.plant_link(b"a link")
        (self.blobs.dir / "sha256" / "zz").write_text("stray file")
        rows = {row["name"]: row for row in self.blobs.entries()}
        self.assertEqual(rows[digest[:2] + "/" + digest]["kind"], "blob")
        linked = sha(b"a link")
        self.assertEqual(rows[linked[:2] + "/" + linked]["kind"], "stray")
        self.assertEqual(rows["zz"]["kind"], "stray")

    def test_n5_a_linked_sha256_level_is_one_stray_and_is_never_entered(self):
        # M10 review N5: entries() followed a linked <dir>/sha256 and listed what lies behind it as blobs.
        foreign = self.base / "foreign"
        digest = store.LocalBlobStore(foreign, self.LIMIT).put(b"outside the store")
        self.blobs.put(b"seed")
        top = self.blobs.dir / "sha256"
        top.rename(self.base / "moved-aside")
        top.symlink_to(foreign / "sha256")
        guarded = [(row["name"], row["kind"]) for row in self.blobs.entries()]
        with mock.patch.object(store, "BLOB_DIR_FLAGS", store.BLOB_DIR_FLAGS & ~os.O_NOFOLLOW):
            removed = [(row["name"], row["kind"]) for row in self.blobs.entries()]
        record_guard("local: entries() of a linked sha256 level",
                     "refused" if guarded == [("sha256", "stray")] else "served",
                     "served" if (digest[:2] + "/" + digest, "blob") in removed else "refused")
        self.assertEqual(guarded, [("sha256", "stray")])
        self.assertIn((digest[:2] + "/" + digest, "blob"), removed)

    def test_n5_a_linked_shard_or_store_directory_is_one_stray(self):
        foreign = self.base / "foreign"
        digest = store.LocalBlobStore(foreign, self.LIMIT).put(b"outside the store")
        self.blobs.put(b"seed")
        (self.blobs.dir / "sha256" / digest[:2]).symlink_to(foreign / "sha256" / digest[:2])
        rows = [(row["name"], row["kind"]) for row in self.blobs.entries()]
        self.assertIn((digest[:2], "stray"), rows)
        self.assertNotIn(digest, [row[0].rpartition("/")[2] for row in rows])
        (self.base / "linked").symlink_to(foreign)
        self.assertEqual([(row["name"], row["kind"]) for row in
                          store.LocalBlobStore(self.base / "linked", self.LIMIT).entries()], [(".", "stray")])
        # Every descriptor entries() opens is closed again.
        fds = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
        before = len(os.listdir(fds))
        for _ in range(20):
            self.blobs.entries()
        self.assertEqual(len(os.listdir(fds)), before)
        # An absent store lists nothing, also when the working directory holds a store layout of its own.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(foreign)
        self.assertEqual(store.LocalBlobStore(self.base / "absent", self.LIMIT).entries(), [])

    def test_n9_a_new_blob_is_durable_once_its_shard_directory_is_synced(self):
        # M10 review N9: put() synced the object but not the directory that holds the renamed name.
        events, real_fsync, real_replace = [], os.fsync, os.replace

        def fsync(descriptor):
            events.append(("fsync", "dir" if store.stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file"))
            return real_fsync(descriptor)

        def replace(*args, **kwargs):
            events.append(("replace",))
            return real_replace(*args, **kwargs)
        with mock.patch.object(store.os, "fsync", fsync), mock.patch.object(store.os, "replace", replace):
            self.blobs.put(b"durable")
        self.assertEqual(events, [("fsync", "file"), ("replace",), ("fsync", "dir")])

    def test_read_regular_refuses_special_and_oversize_files(self):
        os.mkfifo(self.base / "fifo")
        for path in (self.base / "fifo", self.base):
            with self.assertRaises(store.BlobError):
                store.read_regular(path, self.LIMIT)
        (self.base / "big").write_bytes(b"z" * (self.LIMIT + 1))
        with self.assertRaises(store.BlobError):
            store.read_regular(self.base / "big", self.LIMIT)


class InprocStoreTest(StoreContract, unittest.TestCase):
    """RemoteBlobStore over the in-process service: blob_commit goes through lambda_handler."""

    def make_store(self):
        self.config = personal_config(self.base, blobs={"store": "s3", "limit": self.LIMIT})
        path = self.base / "config.json"
        path.write_text(json.dumps(self.config))
        patcher = mock.patch.dict(os.environ, {client.CONFIG_ENV: str(path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        blobs = store.open_blobs(self.config)
        self.assertIsInstance(blobs, client.RemoteBlobStore)
        return blobs

    def object_path(self, digest):
        return Path(self.config["inproc_bucket"]) / client.blob_object_key(digest)

    def plant_meta(self, digest, size):
        self.blobs.remote.call("control", "blob_commit", sha256=digest, size=size,
                               location=client.blob_object_key(digest))

    def test_the_service_records_each_committed_blob(self):
        digest = self.blobs.put(b"committed")
        meta = self.blobs.remote.store.get(*model.blob_key(digest))
        self.assertEqual((meta["size"], meta["location"]), (9, client.blob_object_key(digest)))

    def test_s3_refuses_a_body_that_does_not_match_its_checksum(self):
        shim = self.blobs.presigner
        digest = sha(b"right")
        ticket = shim.prepare(digest, 5)
        request = client.urllib.request.Request(ticket["url"], data=b"wrong", method="PUT",
                                                headers={"x-amz-checksum-sha256": client.blob_checksum(digest)})
        with self.assertRaises(store.BlobError):
            self.blobs._send(request)
        self.assertFalse(self.object_path(digest).exists())

    def test_an_object_without_a_committed_record_is_missing(self):
        path = self.object_path(sha(b"orphan"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"orphan")
        with self.assertRaises(store.BlobMissing):
            self.blobs.get(sha(b"orphan"))

    def test_a_secret_shaped_text_blob_never_leaves_the_host(self):
        data = b"log line with ghp_" + b"a" * 36 + b"\n"
        with self.assertRaises(model.SecretDetected):
            self.blobs.put(data)
        self.assertFalse(self.object_path(sha(data)).exists())
        self.assertIsNone(self.blobs.remote.store.get(*model.blob_key(sha(data))))

    def test_n6_a_presigned_get_that_is_not_https_is_never_sent(self):
        # M10 review N6: put() required https from blob_prepare; get() sent whatever blob_get answered.
        digest = self.blobs.put(b"served over https only")
        sent = []
        real = self.blobs.transfer

        def transfer(request, timeout=None):
            sent.append(request.full_url)
            return real(request, timeout=timeout)
        self.blobs.transfer = transfer
        ticket = self.blobs.presigner.locate(digest)
        for url in ("http" + ticket["url"][len("https"):], None, 7):
            with self.subTest(url=url), mock.patch.object(self.blobs.presigner, "locate",
                                                          return_value=dict(ticket, url=url)):
                with self.assertRaises(model.Unavailable) as caught:
                    self.blobs.get(digest)
                self.assertIn("no https URL", str(caught.exception))
        self.assertEqual(sent, [])
        self.assertEqual(self.blobs.get(digest), b"served over https only")   # positive control
        self.assertEqual(sent, [ticket["url"]])

    def test_an_unreachable_service_commits_nothing(self):
        with mock.patch.object(self.blobs.remote, "call", side_effect=model.Unavailable("network", "down")):
            with self.assertRaises(model.Unavailable):
                self.blobs.put(b"queued later")
        self.assertIsNone(self.blobs.remote.store.get(*model.blob_key(sha(b"queued later"))))


# ---------------------------------------------------------------------------------------------------------
# The option and the boundary

class OptionTest(unittest.TestCase):
    def test_unset_is_none_and_each_malformed_option_fails_closed(self):
        self.assertIsNone(store.blob_settings({"backend": "files"}))
        self.assertIsNone(store.open_blobs({"backend": "dual", "boundary": "personal"}))
        self.assertEqual(store.blob_settings({"blobs": {"store": "local", "dir": "/x"}}),
                         {"store": "local", "dir": "/x", "limit": store.BLOB_LIMIT})
        for blobs in ([], {"store": "nfs"}, {"store": "local", "dir": "relative"}, {"store": "local", "x": 1},
                      {"store": "local", "dir": "/x", "limit": store.BLOB_LIMIT + 1},
                      {"store": "local", "dir": "/x", "limit": True}, {"store": "s3", "dir": "/x"}):
            with self.assertRaises(store.ConfigError, msg=blobs):
                store.blob_settings({"boundary": "personal", "blobs": blobs})

    def test_the_work_boundary_runs_only_local_blobs(self):
        work = {"schema": 1, "boundary": "work", "backend": "sqlite", "path": "/x/ledger.sqlite3"}
        self.assertIsNotNone(store.check_boundary(dict(work, blobs={"store": "local", "dir": "/x/blobs"}), "c"))
        s3 = dict(work, blobs={"store": "s3"})
        guarded = outcome(lambda: store.check_boundary(s3, "c"))
        with mock.patch.object(store, "blob_settings", lambda config, path=None: None):
            removed = outcome(lambda: store.check_boundary(s3, "c"))
        record_guard("config: s3 blobs on the work boundary", guarded, removed)
        self.assertEqual((guarded, removed), ("refused", "served"))

    def test_the_local_store_never_loads_the_network_modules(self):
        code = ("import sys; sys.path.insert(0, %r); import ledger_store; b = ledger_store.open_blobs({'blobs': {'store': 'local', 'dir': %r}}); "
                "b.get(b.put(b'x')); print(sorted(m for m in ('ledger_client', 'urllib.request', 'http.client', "
                "'socket') if m in sys.modules))")
        with tempfile.TemporaryDirectory() as directory:
            done = subprocess.run([sys.executable, "-I", "-c", code % (str(HERE), directory + "/blobs")],
                                  capture_output=True, text=True, timeout=30,
                                  env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(HERE)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "[]")

    def test_references_parse_only_the_exact_form(self):
        digest = sha(b"r")
        self.assertEqual(store.parse_blob_ref("blob:sha256:" + digest), digest)
        for value in ("blob:sha256:" + digest.upper(), "blob:sha256:" + digest + "x", "/blob:sha256:" + digest,
                      "blob:sha1:" + digest[:40], None, 7):
            self.assertIsNone(store.parse_blob_ref(value))


# ---------------------------------------------------------------------------------------------------------
# tasks.py, inbox.py and prune.py end to end; C5 on both stores

DRIVER = r'''
import sys
sys.path.insert(0, sys.argv[1])
import tasks
# Negative control: the blob reference guard removed (a well-formed reference is accepted unread).
tasks.blob_reference = lambda store, value, what, *_context: tasks.ledger_store.parse_blob_ref(value)
sys.exit(tasks.main(sys.argv[2:]))
'''

CONTAINMENT_DRIVER = r'''
import sys
sys.path.insert(0, sys.argv[1])
import tasks


class Everything:
    def __contains__(self, _sha):
        return True


# Negative control (review B2): the reference containment guard removed (every stored blob counts as contained).
tasks.ledger_store.contained_blob_shas = lambda *_args, **_kwargs: Everything()
sys.exit(tasks.main(sys.argv[2:]))
'''

INBOX_DRIVER = r'''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import inbox
# Negative control (review B2): inbox.py blob's containment guard removed (every path lies inside the roots).
inbox.attempt_roots = lambda _directory, _args: [Path("/")]
sys.exit(inbox.main(sys.argv[2:]))
'''

PRUNE_DRIVER = r'''
import sys
sys.path.insert(0, sys.argv[1])
import prune
# Negative control (review B1): the item store's FILE#/BLOB# shas left out of the keep set.
prune.ledger_store.item_store_blob_shas = lambda _ledger: None
sys.argv = ["prune.py", *sys.argv[2:]]
sys.exit(prune.main())
'''

HOST_DRIVER = r'''
import sys
sys.path.insert(0, sys.argv[1])
import ledger_client
import tasks
# A work host's name (ledger_client.DENIED_HOSTS): the personal ledger service is refused on it.
ledger_client.hostname = lambda: "ab12cd34ef"
sys.exit(tasks.main(sys.argv[2:]))
'''


class LedgerFlow:
    """test_envelopes' private-ledger fixture plus a client config naming its root."""

    setUp_fixture = test_envelopes.EnvelopeTest.setUp
    call = test_envelopes.EnvelopeTest.call
    mutate = test_envelopes.EnvelopeTest.mutate
    start = test_envelopes.EnvelopeTest.start
    envelope = test_envelopes.EnvelopeTest.envelope

    def configure(self, blobs):
        """Write the client config: files backend (or the in-process service for s3) with the given option."""
        self.config_path = self.root / "client-config.json"
        state = self.root / "state"
        if blobs is None:
            config = {"backend": "files", "ledger_root": str(state)}
        elif blobs == "local":
            config = {"backend": "files", "ledger_root": str(state),
                      "blobs": {"store": "local", "dir": str(self.root / "cos-ledger" / "blobs")}}
        else:
            config = personal_config(self.root, backend="dual", ledger_root=str(state))
            config["inproc_fail"] = str(self.root / "inproc-fail")
        self.config = config
        self.config_path.write_text(json.dumps(config))
        self.env.update(COS_LEDGER_CONFIG=str(self.config_path), COS_LEDGER_STATE=str(self.root / "client-state"))
        patcher = mock.patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.config_path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return store.open_blobs(config) if blobs else None

    def patched_call(self, *args, driver=DRIVER):
        done = subprocess.run([sys.executable, "-c", driver, str(HERE), *args], env=self.env, capture_output=True,
                              text=True, timeout=60)
        return done

    def report_blob(self, blobs, data):
        """The worker's report as a blob, and how the envelope cites it: inbox.py blob and the reference for the
        local store; for s3 the report is cited by path and receive copies it through the in-process service
        (a worker's s3 `inbox.py blob` needs the work function, which WorkerS3BlobTest covers)."""
        report = self.directory / "report.md"
        report.write_bytes(data)
        if blobs.kind != "local":
            return str(report), store.blob_ref(sha(data)), report
        task = self.call("show", self.task)["task"]
        nonce = task["attempts"][-1]["nonce"]
        done = subprocess.run([sys.executable, str(INBOX), "blob", "--task-dir", str(self.directory),
                               "--task-id", self.task, "--attempt", str(len(task["attempts"])), "--nonce", nonce,
                               "--file", str(report)], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual((answer["sha256"], answer["size"], answer["store"]), (sha(data), len(data), "local"))
        return answer["blob"], answer["blob"], report


class C5Flow(LedgerFlow):
    MODE = None

    def setUp(self):
        self.setUp_fixture()
        self.blobs = self.configure(self.MODE)
        self.start()

    def test_c5_check_report_and_envelope_round_trip_byte_identically(self):
        cited, report_ref, report = self.report_blob(self.blobs, "# report\n\nsynthetic findings, no worker\n".encode())
        attempt = len(self.call("show", self.task)["task"]["attempts"])
        brief = self.directory / f"brief-{attempt}.md"
        brief.write_text("synthetic brief for the fixture attempt\n")
        envelope_path = self.envelope(artifacts=[str(self.evidence), cited],
                                      criteria=[{"criterion": "fixture check", "status": "pass",
                                                 "evidence": cited}])
        received = self.mutate("receive", "--file", str(envelope_path))
        stored = received["blobs"]
        self.assertEqual(stored["envelope"], sha(envelope_path.read_bytes()))
        self.assertEqual(stored["evidence"], {str(self.evidence): sha(self.evidence.read_bytes()),
                                              cited: store.parse_blob_ref(report_ref),
                                              str(brief): sha(brief.read_bytes())})
        self.assertNotIn("errors", stored)
        log = self.directory / "check-0.log"
        log.write_bytes(b"synthetic controller check output\nexit 0\n")
        checked = self.mutate("check", "--file", str(log), "--exit-status", "0", "--note", "fixture")
        self.assertEqual(checked["blob"], store.blob_ref(sha(log.read_bytes())))
        by_ref = self.mutate("check", "--file", report_ref, "--exit-status", "0", "--note", "by reference")
        self.assertEqual((by_ref["check"]["file"], by_ref["check"]["sha256"]),
                         (report_ref, store.parse_blob_ref(report_ref)))

        # Byte identity: each file and the bytes its blob serves.
        pairs = {"check output": log, "report": report, "envelope artifact": self.evidence,
                 "envelope": envelope_path, "brief": brief}
        identical = {name: self.blobs.get(sha(path.read_bytes())) == path.read_bytes() for name, path in pairs.items()}
        self.assertEqual(identical, dict.fromkeys(pairs, True))

        task = self.call("show", self.task)["task"]
        self.assertEqual(task["history"][-3]["blobs"], stored)   # the receive entry, before the two checks
        c5 = store.c5_blobs(task, self.blobs)
        rows = store.task_evidence(task)
        self.assertEqual((c5["resolved"], c5["failures"]), (len(rows), []))
        # 2 checks, envelope, 3 receive rows, and (local, where the envelope cites the report by reference) the
        # artifact and evidence references.
        self.assertEqual(len(rows), 8 if self.blobs.kind == "local" else 6)

        # Negative control: one stored blob removed (the first check's output) fails C5 for that row only.
        self.drop(sha(log.read_bytes()))
        broken = store.c5_blobs(task, self.blobs)
        self.assertEqual([f["sha256"] for f in broken["failures"]], [sha(log.read_bytes())])
        keep(f"c5-{self.blobs.kind}.json", {
            "store": self.blobs.kind, "task": self.task, "rows": rows, "identical": identical, "c5": c5,
            "negative_control_one_blob_removed": broken})
        if self.MODE == "s3":
            import ledger_conservation
            from item_store import SqliteItemStore
            service = SqliteItemStore(self.config["inproc_store"])
            try:
                parity = ledger_conservation.c3_projection(
                    ledger_conservation.frozen_tasks(self.root / "state"), service)
            finally:
                service.close()
            self.assertTrue(parity["pass"], parity)

    def test_a_missing_or_corrupt_blob_reference_is_refused_and_passes_without_the_guard(self):
        """receive and check refuse the reference; with tasks.blob_reference removed (DRIVER) the same check
        is recorded, so the refusal is the guard's doing."""
        missing = store.blob_ref(sha(b"never stored"))
        stored = self.blobs.put(b"stored then corrupted")
        self.corrupt(stored, b"stored then CORRUPTED")
        for name, ref in (("missing", missing), ("corrupt", store.blob_ref(stored))):
            path = self.envelope(artifacts=[str(self.evidence), ref])
            refused = self.mutate("receive", "--file", str(path), ok=False)
            self.assertIn("artifact blob is refused: " + ref, refused["error"])
            self.assertEqual(self.call("show", self.task)["task"]["state"], "running")
            refused = self.mutate("check", "--file", ref, "--exit-status", "0", "--note", "x", ok=False)
            self.assertIn("check file blob is refused: " + ref, refused["error"])
            control = self.patched_call("check", self.task, "--owner", self.owner, "--file", ref,
                                        "--exit-status", "0", "--note", "guard removed")
            record_guard(f"{self.blobs.kind}: {name} blob reference (receive and check)",
                         "refused", "served" if control.returncode == 0 else "refused")
            self.assertEqual(control.returncode, 0, control.stderr)
            self.assertEqual(json.loads(control.stdout)["check"]["file"], ref)

    def drop(self, digest):
        if self.blobs.kind == "local":
            self.blobs.remove(digest)
        else:
            (Path(self.config["inproc_bucket"]) / client.blob_object_key(digest)).unlink()

    def corrupt(self, digest, data):
        path = (self.blobs.location(digest) if self.blobs.kind == "local"
                else Path(self.config["inproc_bucket"]) / client.blob_object_key(digest))
        path.write_bytes(data)


class LocalC5Test(C5Flow, unittest.TestCase):
    MODE = "local"


class InprocC5Test(C5Flow, unittest.TestCase):
    MODE = "s3"


class OptionUnsetTest(LedgerFlow, unittest.TestCase):
    """Without the option, a reference is refused exactly as on main and nothing is recorded or stored."""

    def setUp(self):
        self.setUp_fixture()
        self.configure(None)
        self.start()

    def test_references_are_refused_as_paths_and_nothing_is_recorded(self):
        ref = store.blob_ref(sha(self.evidence.read_bytes()))
        path = self.envelope(artifacts=[ref])
        refused = self.mutate("receive", "--file", str(path), ok=False)
        self.assertIn("artifact must be a regular file inside the task or checkout: " + ref, json.dumps(refused))
        received = self.mutate("receive", "--file", str(self.envelope()))
        self.assertNotIn("blobs", received)
        log = self.directory / "check-0.log"
        log.write_text("exit 0")
        checked = self.mutate("check", "--file", str(log), "--exit-status", "0", "--note", "x")
        self.assertNotIn("blob", checked)
        self.mutate("check", "--file", ref, "--exit-status", "0", "--note", "x", ok=False)
        task = self.call("show", self.task)["task"]
        self.assertFalse(any("blobs" in entry for entry in task["history"]))
        self.assertFalse((self.root / "cos-ledger").exists())

    def test_inbox_blob_is_refused(self):
        task = self.call("show", self.task)["task"]
        done = subprocess.run([sys.executable, str(INBOX), "blob", "--task-dir", str(self.directory), "--task-id",
                               self.task, "--attempt", str(len(task["attempts"])),
                               "--nonce", task["attempts"][-1]["nonce"], "--file", str(self.evidence)],
                              env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 1)
        self.assertIn('sets no "blobs" option', done.stderr)


class InboxBlobTest(LedgerFlow, unittest.TestCase):
    def setUp(self):
        self.setUp_fixture()
        self.blobs = self.configure("local")
        self.start()
        task = self.call("show", self.task)["task"]
        self.identity = ["--task-dir", str(self.directory), "--task-id", self.task,
                         "--attempt", str(len(task["attempts"])), "--nonce", task["attempts"][-1]["nonce"]]

    def inbox(self, *args):
        return subprocess.run([sys.executable, str(INBOX), "blob", *self.identity, *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_refusals(self):
        (self.directory / "big.bin").write_bytes(b"0" * 10)
        cases = {"relative": ["--file", "report.md"], "missing": ["--file", str(self.directory / "none")],
                 "directory": ["--file", str(self.directory)]}
        for name, args in cases.items():
            done = self.inbox(*args)
            self.assertEqual(done.returncode, 1, name)
            self.assertIn("refused", done.stderr, name)
        config = json.loads(self.config_path.read_text())
        config["blobs"]["limit"] = 5
        self.config_path.write_text(json.dumps(config))
        done = self.inbox("--file", str(self.directory / "big.bin"))
        self.assertEqual(done.returncode, 1)
        self.assertIn("exceeds the 5 byte limit", done.stderr)
        config["ledger_root"] = str(self.root / "another-ledger")
        self.config_path.write_text(json.dumps(config))
        done = self.inbox("--file", str(self.evidence))
        self.assertIn("another ledger root", done.stderr)


class ContainmentTest(LedgerFlow, unittest.TestCase):
    """Review B2 (scenario S05): `inbox.py blob` stores only a file inside the task directory or the live
    attempt's checkout or work root, and a reference is accepted only for a blob this task already holds or this
    attempt stored through `inbox.py blob`; each guard has a negative control."""

    def setUp(self):
        self.setUp_fixture()
        self.blobs = self.configure("local")
        self.start()
        task = self.call("show", self.task)["task"]
        self.attempt, self.nonce = len(task["attempts"]), task["attempts"][-1]["nonce"]
        self.identity = ["--task-dir", str(self.directory), "--task-id", self.task,
                         "--attempt", str(self.attempt), "--nonce", self.nonce]
        self.outside = self.root / "home" / ".config" / "gh-like-hosts.yml"
        self.outside.parent.mkdir(parents=True)
        self.outside.write_bytes(b"github.com:\n  oauth_token: fixture-not-a-token\n")

    def inbox(self, *args, driver=None):
        command = ([sys.executable, "-c", driver, str(HERE), "blob"] if driver else
                   [sys.executable, str(INBOX), "blob"])
        return subprocess.run([*command, *self.identity, *args], env=self.env, capture_output=True, text=True,
                              timeout=30)

    def test_inbox_blob_refuses_a_file_outside_the_roots_and_stores_it_without_the_guard(self):
        digest = sha(self.outside.read_bytes())
        link = self.directory / "linked.yml"
        link.symlink_to(self.outside)
        for name in (str(self.outside), str(link)):
            done = self.inbox("--file", name)
            self.assertEqual(done.returncode, 1, name)
            answer = json.loads(done.stdout)
            self.assertEqual(answer["status"], "refused")
            self.assertIn("inside the task directory or the attempt's checkout", answer["error"])
        self.assertFalse(self.blobs.exists(digest))
        self.assertFalse((self.directory / f"blob-refs-{self.attempt}.jsonl").exists())
        wrong = list(self.identity)
        wrong[-1] = "0" * 16
        done = subprocess.run([sys.executable, str(INBOX), "blob", *wrong, "--file", str(self.evidence)],
                              env=self.env, capture_output=True, text=True, timeout=30)
        self.assertIn("live attempt", json.loads(done.stdout)["error"])
        control = self.inbox("--file", str(self.outside), driver=INBOX_DRIVER)
        record_guard("inbox blob: a file outside the task and checkout (review B2, S05)", "refused",
                     "served" if control.returncode == 0 else "refused")
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertTrue(self.blobs.exists(digest))

    def test_a_reference_to_an_uncontained_blob_is_refused_and_accepted_without_the_guard(self):
        digest = self.blobs.put(self.outside.read_bytes())   # stored by another route (another task, by hand)
        ref = store.blob_ref(digest)
        refused = self.mutate("receive", "--file", str(self.envelope(artifacts=[str(self.evidence), ref])),
                              ok=False)
        self.assertIn("artifact blob is not contained evidence of this attempt: " + ref, refused["error"])
        refused = self.mutate("check", "--file", ref, "--exit-status", "0", "--note", "x", ok=False)
        self.assertIn("check file blob is not contained evidence of this attempt: " + ref, refused["error"])
        # A provenance line naming an outside source is not trusted: tasks.py checks its roots again.
        forged = {"sha256": digest, "file": str(self.outside), "nonce": self.nonce, "at": "2026-12-11T00:00:00Z"}
        (self.directory / f"blob-refs-{self.attempt}.jsonl").write_text(json.dumps(forged) + "\n")
        self.mutate("check", "--file", ref, "--exit-status", "0", "--note", "x", ok=False)
        control = self.patched_call("check", self.task, "--owner", self.owner, "--file", ref, "--exit-status", "0",
                                    "--note", "guard removed", driver=CONTAINMENT_DRIVER)
        record_guard("reference to a blob this attempt did not store (review B2, S05)", "refused",
                     "served" if control.returncode == 0 else "refused")
        self.assertEqual(control.returncode, 0, control.stderr)

    def test_positive_control_a_contained_file_stored_by_inbox_blob_is_received_by_reference(self):
        report = self.directory / "report.md"
        report.write_bytes(b"contained report\n")
        done = self.inbox("--file", str(report))
        self.assertEqual(done.returncode, 0, done.stderr)
        ref = json.loads(done.stdout)["blob"]
        received = self.mutate("receive", "--file", str(self.envelope(artifacts=[str(self.evidence), ref])))
        self.assertEqual(received["blobs"]["evidence"][ref], sha(b"contained report\n"))


class UnavailableS3Test(LedgerFlow, unittest.TestCase):
    """Review N1 (scenario S08a): an s3 option whose service cannot be opened (no service fields, or a denied
    host) never gives a traceback: path checks and receives proceed with the copy error recorded (decision 6),
    and references are refused with a JSON error."""

    def setUp(self):
        self.setUp_fixture()
        self.configure(None)
        self.start()
        self.config_path.write_text(json.dumps({"schema": 1, "boundary": "personal", "backend": "files",
                                                "ledger_root": str(self.root / "state"),
                                                "blobs": {"store": "s3"}}))

    def run_both(self, driver=None):
        log = self.directory / "check-0.log"
        log.write_text("check output")
        args = ("check", self.task, "--owner", self.owner, "--file", str(log), "--exit-status", "0", "--note", "x")
        checked = self.patched_call(*args, driver=driver) if driver else subprocess.run(
            [sys.executable, str(TASKS), *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertNotIn("Traceback", checked.stderr)
        self.assertIn("blob store unavailable: Unavailable", json.loads(checked.stdout)["blob"]["error"])
        ref = store.blob_ref(sha(b"anything"))
        refused = self.mutate("check", "--file", ref, "--exit-status", "0", "--note", "x", ok=False)
        self.assertIn("check file blob is refused: " + ref, refused["error"])
        return json.loads(checked.stdout)

    def test_missing_service_fields_degrade_to_recorded_copy_errors(self):
        self.run_both()
        task = self.call("show", self.task)["task"]
        self.assertEqual(len(task["attempts"][-1]["checks"]), 1)   # the path check is recorded
        received = self.mutate("receive", "--file", str(self.envelope()))
        self.assertTrue(received["blobs"]["errors"])

    def test_a_denied_host_refuses_a_personal_config(self):
        """Review note N4: on a work host ledger_client.read_config refuses a personal config, so the command fails
        closed with a JSON error before any blob or service call, and records no check."""
        log = self.directory / "check-0.log"
        log.write_text("check output")
        checked = self.patched_call("check", self.task, "--owner", self.owner, "--file", str(log), "--exit-status",
                                    "0", "--note", "x", driver=HOST_DRIVER)
        self.assertEqual(checked.returncode, 1, checked.stderr)
        self.assertNotIn("Traceback", checked.stderr)
        self.assertIn("ab12cd34ef is a work host, so its boundary must be \"work\"", json.loads(checked.stderr)["error"])
        self.assertEqual(self.call("show", self.task)["task"]["attempts"][-1].get("checks") or [], [])


class PruneBlobTest(LedgerFlow, unittest.TestCase):
    def setUp(self):
        self.setUp_fixture()
        self.blobs = self.configure("local")
        self.start()
        log = self.directory / "check-0.log"
        log.write_bytes(b"referenced check output")
        self.mutate("check", "--file", str(log), "--exit-status", "0", "--note", "x")
        self.referenced = sha(log.read_bytes())
        self.orphan_old = self.blobs.put(b"unreferenced and old")
        self.orphan_young = self.blobs.put(b"unreferenced and young")
        past = time.time() - 8 * 86400
        for digest in (self.referenced, self.orphan_old):
            os.utime(self.blobs.location(digest), (past, past))

    def prune(self, *args, env=None):
        done = subprocess.run([sys.executable, str(PRUNE), "--blobs", *args], env=env or self.env,
                              capture_output=True, text=True, timeout=60)
        return done.returncode, json.loads(done.stdout)

    def test_dry_run_then_apply_removes_only_old_unreferenced_blobs(self):
        code, dry = self.prune()
        self.assertEqual((code, dry["would_remove"], dry["removed"]), (0, [self.orphan_old], []))
        self.assertTrue(self.blobs.exists(self.orphan_old))
        code, applied = self.prune("--apply")
        self.assertEqual((code, applied["removed"], applied["referenced"], applied["young"]),
                         (0, [self.orphan_old], 1, 1))
        self.assertFalse(self.blobs.exists(self.orphan_old))
        self.assertTrue(self.blobs.exists(self.referenced))
        self.assertTrue(self.blobs.exists(self.orphan_young))
        keep("prune-blobs.json", {"dry_run": dry, "apply": applied})

    def test_reference_guard_negative_control(self):
        import prune
        ledger = store.open(self.root / "state")
        # M10 review N10: the guarded row is observed (a dry run with the guard), not written as a literal.
        kept = prune.sweep_blobs(ledger, self.blobs, apply=False, grace_days=7, now=time.time())
        with mock.patch.object(store, "task_blob_shas", lambda task: set()):
            result = prune.sweep_blobs(ledger, self.blobs, apply=True, grace_days=7, now=time.time())
        record_guard("prune: a referenced blob kept by the sweep",
                     "served" if self.referenced in kept["would_remove"] else "refused",
                     "served" if self.referenced in result["removed"] else "refused")
        self.assertNotIn(self.referenced, kept["would_remove"])
        self.assertIn(self.referenced, result["removed"])

    def test_n5_apply_over_a_linked_sha256_level_removes_nothing_and_answers_json(self):
        # M10 review N5: the dry run listed the files behind the link and --apply ended in a traceback.
        top = self.blobs.dir / "sha256"
        foreign = self.root / "foreign-sha256"
        top.rename(foreign)
        top.symlink_to(foreign)
        code, result = self.prune("--apply")
        self.assertEqual((code, result["status"], result["blobs"], result["removed"], result["strays"]),
                         (0, "ok", 0, [], ["sha256"]))
        self.assertTrue((foreign / self.orphan_old[:2] / self.orphan_old).exists())

    def test_an_unreadable_task_record_stops_the_sweep(self):
        (self.directory / "task.json").write_text("{not json")
        code, result = self.prune("--apply")
        self.assertEqual((code, result["status"], result["unreadable"]), (1, "error", [self.task]))
        self.assertTrue(self.blobs.exists(self.orphan_old))

    def test_without_the_option_nothing_is_swept(self):
        self.config_path.write_text(json.dumps({"backend": "files", "ledger_root": str(self.root / "state")}))
        code, result = self.prune("--apply")
        self.assertEqual((code, result), (0, {"status": "ok", "blobs": "not configured"}))
        self.assertTrue(self.blobs.exists(self.orphan_old))

    def test_blobs_takes_no_task_selection(self):
        done = subprocess.run([sys.executable, str(PRUNE), "--blobs", "--terminal"], env=self.env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 2)


class SqlitePruneTest(LedgerFlow, unittest.TestCase):
    """Review B1 (scenarios S10 and S10b): on the work-mac shape (SQLite ledger after the M4w import, local blobs
    in the import's own directory) the sweep keeps every sha256 a FILE# or BLOB# item names, so the C10 rollback
    export still restores every imported file."""

    def setUp(self):
        self.setUp_fixture()
        self.configure(None)
        self.start()
        self.state = self.root / "state"
        self.log = self.directory / "check-0.log"

    def run_script(self, name, *args, driver=None):
        command = [sys.executable, "-c", driver, str(HERE)] if driver else [sys.executable, str(HERE / name)]
        return subprocess.run([*command, *args], env=self.env, capture_output=True, text=True, timeout=120)

    def import_and_age(self):
        work = self.root / "cos-ledger"
        work.mkdir(mode=0o700)
        self.db = work / "ledger.sqlite3"
        done = self.run_script("ledger_import.py", "--from", str(self.state), "--to", "sqlite:" + str(self.db))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.blob_dir = work / "blobs"
        self.config_path.write_text(json.dumps({"backend": "sqlite", "boundary": "work", "path": str(self.db),
                                                "ledger_root": str(self.state),
                                                "blobs": {"store": "local", "dir": str(self.blob_dir)}}))
        past = time.time() - 30 * 86400
        for path in (self.blob_dir / "sha256").rglob("*"):
            if path.is_file():
                os.utime(path, (past, past))

    def export_restores_check_file(self, name):
        done = self.run_script("ledger_export.py", "--from", "sqlite:" + str(self.db),
                               "--to", "files:" + str(self.root / name))
        self.assertEqual(done.returncode, 0, done.stderr)
        return (self.root / name / self.task / "check-0.log").is_file()

    def test_s10_imported_evidence_changed_since_its_check_survives_the_sweep(self):
        self.log.write_bytes(b"check output as recorded")
        self.mutate("check", "--file", str(self.log), "--exit-status", "0", "--note", "x")
        self.log.write_bytes(b"check output appended after the check\n")   # changed-since-check
        current = sha(self.log.read_bytes())
        self.import_and_age()
        self.assertTrue(store.LocalBlobStore(self.blob_dir).exists(current))
        self.assertTrue(self.export_restores_check_file("export-before"))
        dry = json.loads(self.run_script("prune.py", "--blobs").stdout)
        self.assertNotIn(current, dry["would_remove"])
        self.assertGreaterEqual(dry["item_store_shas"], 1)
        applied = self.run_script("prune.py", "--blobs", "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        applied = json.loads(applied.stdout)
        self.assertNotIn(current, applied["removed"])
        self.assertTrue(self.export_restores_check_file("export-after"))
        keep("prune-blobs-sqlite.json", {"S10_dry_run": dry, "S10_apply": applied})
        control = self.run_script(None, "--blobs", "--apply", driver=PRUNE_DRIVER)
        removed = json.loads(control.stdout)["removed"]
        record_guard("prune on SQLite: an imported FILE# blob (review B1, S10)", "refused",
                     "served" if current in removed else "refused")
        self.assertIn(current, removed)
        self.assertFalse(self.export_restores_check_file("export-after-control"))

    def test_s10b_positive_control_unchanged_import_is_kept(self):
        self.log.write_bytes(b"check output unchanged since the check")
        self.mutate("check", "--file", str(self.log), "--exit-status", "0", "--note", "x")
        self.import_and_age()
        applied = json.loads(self.run_script("prune.py", "--blobs", "--apply").stdout)
        self.assertNotIn(sha(self.log.read_bytes()), applied["removed"])
        self.assertTrue(self.export_restores_check_file("export-after"))


# The worker's S3 path: inbox.py blob through the work function with the attempt's own credentials.
import test_worker_ledger as worker  # noqa: E402


class WorkerS3BlobTest(worker.WorkerLedgerCase):
    def setUp(self):
        super().setUp()
        self.config.update(blobs={"store": "s3"}, inproc_bucket=str(self.base / "bucket"),
                           ledger_root=str(self.tasks_root))
        self.config_path.write_text(json.dumps(self.config))
        task_dir = self.tasks_root / worker.TASK
        (task_dir / "evidence-roots-1.json").write_text(json.dumps({
            "schema": "evidence-roots-v1", "task_id": worker.TASK, "attempt": 1, "nonce": worker.NONCE,
            "roots": [str(task_dir.resolve())],
        }), encoding="utf-8")

    def blob(self, path, env=None):
        return self.inbox("blob", "--task-dir", str(self.tasks_root / worker.TASK), "--task-id", worker.TASK,
                          "--attempt", "1", "--nonce", worker.NONCE, "--file", str(path), env=env)

    def test_a_report_blob_committed_by_the_worker_lets_its_envelope_cite_it(self):
        report = self.tasks_root / worker.TASK / "report.md"
        report.write_bytes(b"worker report\n")
        done = self.blob(report)
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout)
        self.assertEqual((answer["sha256"], answer["store"]), (sha(b"worker report\n"), "s3"))
        controller_blobs = client.open_blob_store(self.config, remote=self.controller)
        self.assertEqual(controller_blobs.get(answer["sha256"]), b"worker report\n")
        session = worker.aws_creds.AttemptCredentials(worker.cosl.creds_path(worker.TASK, 1, self.state),
                                                      worker.TASK, 1)
        remote = worker.cosl.open_work(self.config, session)
        body = json.dumps({"task_id": worker.TASK, "attempt": 1})
        with self.assertRaises(model.Rejected):
            remote.call("work", "publish_envelope", task_id=worker.TASK, attempt=1, nonce=worker.NONCE, body=body,
                        artifacts=[sha(b"not a committed blob")])
        posted = remote.call("work", "publish_envelope", task_id=worker.TASK, attempt=1, nonce=worker.NONCE,
                             body=body, artifacts=[answer["sha256"]])
        self.assertFalse(posted.get("existing"))

    def test_s3_from_a_worker_needs_work_mode(self):
        env = dict(os.environ, COS_LEDGER_MODE="files")
        done = self.blob(self.tasks_root / worker.TASK / "task.json", env=env)
        self.assertEqual(done.returncode, 1)
        self.assertIn("COS_LEDGER_MODE=work", done.stderr)


class RemoteStoreInboxTest(unittest.TestCase):
    def test_inbox_blob_and_post_handle_stale_or_sqlite_export(self):
        import shutil
        import test_remote_store as trs
        tmp = Path(tempfile.mkdtemp(prefix="cos-inbox-remote-"))
        self.addCleanup(shutil.rmtree, tmp)
        host = trs.Host(tmp, "remote")
        cfg = json.loads(host.config.read_text(encoding="utf-8"))
        cfg["blobs"] = {"store": "local"}
        host.config.write_text(json.dumps(cfg), encoding="utf-8")
        tid = "0123456789abcdef"
        work_root = tmp / "work-root"
        work_root.mkdir(mode=0o700)
        live = {
            **trs.new_task(tid),
            "cwd": str(work_root),
            "attempts": [{"number": 1, "nonce": "a" * 16,
                          "execution_context": {"work_root": str(work_root), "execution_cwd": str(work_root)}}],
        }
        import item_store
        import ledger_import
        seed = tmp / "seed"
        (seed / tid).mkdir(parents=True)
        (seed / tid / "task.json").write_text(json.dumps(live), encoding="utf-8")
        service = item_store.SqliteItemStore(host.service)
        try:
            ledger_import.import_ledger(seed, service)
        finally:
            service.close()
        tdir = host.root / tid
        tdir.mkdir(parents=True, exist_ok=True)
        report = work_root / "report.md"
        report.write_bytes(b"remote report\n")
        env = {**os.environ, "COS_LEDGER_CONFIG": str(host.config), "COS_LEDGER_STATE": str(host.state)}
        identity = ["--task-dir", str(tdir), "--task-id", tid, "--attempt", "1", "--nonce", "a" * 16]
        posted = subprocess.run([sys.executable, str(INBOX), "post", *identity, "--kind", "note", "--text", "hi"],
                                env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(posted.returncode, 0, posted.stderr)
        stored = subprocess.run([sys.executable, str(INBOX), "blob", *identity, "--file", str(report)],
                                env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(stored.returncode, 0, stored.stderr)
        # In COS_LEDGER_MODE=work, inbox.py blob must use evidence-roots-1.json and refuse without it
        # even if a stale task.json exists.
        (tdir / "task.json").write_text(json.dumps(live), encoding="utf-8")
        work_env = {**env, "COS_LEDGER_MODE": "work"}
        refused = subprocess.run([sys.executable, str(INBOX), "blob", *identity, "--file", str(report)],
                                 env=work_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("evidence-roots-1.json", refused.stdout + refused.stderr)
        (tdir / "evidence-roots-1.json").write_text(json.dumps({
            "schema": "evidence-roots-v1", "task_id": tid, "attempt": 1, "nonce": "a" * 16,
            "roots": [str(tdir.resolve()), str(work_root.resolve())],
        }), encoding="utf-8")
        allowed = subprocess.run([sys.executable, str(INBOX), "blob", *identity, "--file", str(report)],
                                 env=work_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)


class InboxLocalRecordTest(unittest.TestCase):
    """What inbox.py takes as proof of the task: a local record for post and tasks, the live attempt for blob."""

    TASK = "0123456789abcdef"

    def setUp(self):
        import shutil
        import test_remote_store as trs
        self.tmp = Path(tempfile.mkdtemp(prefix="cos-inbox-local-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.host = trs.Host(self.tmp, "remote")
        config = json.loads(self.host.config.read_text(encoding="utf-8"))
        config["blobs"] = {"store": "local"}
        self.host.config.write_text(json.dumps(config), encoding="utf-8")
        self.dir = self.host.root / self.TASK
        self.dir.mkdir(mode=0o700)
        self.report = self.dir / "report.md"
        self.report.write_bytes(b"report\n")

    def run_inbox(self, command, *args, attempt=1, nonce="a" * 16, mode=None):
        env = {**os.environ, "COS_LEDGER_CONFIG": str(self.host.config), "COS_LEDGER_STATE": str(self.host.state)}
        env.pop("COS_LEDGER_MODE", None)
        if mode:
            env["COS_LEDGER_MODE"] = mode
        return subprocess.run([sys.executable, str(INBOX), command, "--task-dir", str(self.dir), "--task-id", self.TASK,
                               "--attempt", str(attempt), "--nonce", nonce, *args],
                              env=env, capture_output=True, text=True, timeout=60)

    def post(self, **options):
        return self.run_inbox("post", "--kind", "blocked", "--text", "stuck", **options)

    def checklist(self, **options):
        return self.run_inbox("tasks", "--items", '[{"text": "Build", "state": "doing"}]', **options)

    def blob(self, **options):
        return self.run_inbox("blob", "--file", str(self.report), **options)

    def roots(self, attempt, nonce="a" * 16):
        (self.dir / f"evidence-roots-{attempt}.json").write_text(json.dumps({
            "schema": "evidence-roots-v1", "task_id": self.TASK, "attempt": attempt, "nonce": nonce,
            "roots": [str(self.dir)]}), encoding="utf-8")

    def assert_delivered(self, **options):
        posted = self.post(**options)
        self.assertEqual(posted.returncode, 0, posted.stderr)
        self.assertTrue((self.dir / "inbox" / json.loads(posted.stdout)["posted"]).is_file())
        recorded = self.checklist(**options)
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual(json.loads((self.dir / "checklist-1.json").read_text(encoding="utf-8"))["items"],
                         [{"text": "Build", "state": "doing"}])

    def test_work_mode_reports_need_only_the_attempt_brief(self):
        (self.dir / "brief-1.md").write_text("brief\n", encoding="utf-8")
        self.assert_delivered(mode="work")
        # The brief of another attempt does not vouch for this one.
        refused = self.checklist(mode="work", attempt=2)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertFalse((self.dir / "checklist-2.json").exists())

    def test_reports_are_delivered_during_a_service_outage(self):
        self.host.down.write_text("503")
        for name in ("task.json", "brief-1.md", "evidence-roots-1.json"):
            with self.subTest(local_record=name):
                (self.dir / name).write_text("{}\n", encoding="utf-8")
                try:
                    self.assert_delivered()
                finally:
                    (self.dir / name).unlink()

    def test_an_outage_is_not_reported_as_a_missing_record(self):
        missing = self.post()
        self.assertEqual(missing.returncode, 1, missing.stdout)
        self.assertIn("no ledger task.json", missing.stderr)
        self.host.down.write_text("503")
        for command in (self.post, self.checklist, self.blob):
            with self.subTest(command=command.__name__):
                refused = command()
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertIn("unavailable", refused.stderr)
                self.assertNotIn("task.json", refused.stderr)
        # blob needs the service's own record: a local file does not stand in for it.
        (self.dir / "task.json").write_text(json.dumps({"id": self.TASK, "attempts": [
            {"number": 1, "nonce": "a" * 16}]}), encoding="utf-8")
        refused = self.blob()
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("unavailable", refused.stderr)

    def test_work_mode_blob_refuses_an_attempt_that_is_no_longer_live(self):
        self.roots(1)
        stored = self.blob(mode="work")
        self.assertEqual(stored.returncode, 0, stored.stderr)
        for name in ("evidence-roots-2.json", "brief-2.md", "brief-10.md"):
            with self.subTest(newer=name):
                (self.dir / name).write_text("{}\n", encoding="utf-8")
                try:
                    refused = self.blob(mode="work")
                finally:
                    (self.dir / name).unlink()
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertIn("live attempt", refused.stderr)
        # The newer attempt itself is not stopped by the older attempt's files.
        (self.dir / "brief-1.md").write_text("brief\n", encoding="utf-8")
        self.roots(2, "b" * 16)
        stored = self.blob(mode="work", attempt=2, nonce="b" * 16)
        self.assertEqual(stored.returncode, 0, stored.stderr)


if __name__ == "__main__":
    unittest.main()
