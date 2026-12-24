#!/usr/bin/env python3
"""The ledger storage seam (ledger design sections 4.1 and 13, step M2).

Every script reaches the ledger through the store that `open(root)` returns. M2 ships one backend,
`FileStore`, which keeps today's file layout and its exact bytes:

    <root>/.lock                       ledger lock: exclusive for commands, shared for read-only sweeps; while a
                                       command holds it, one JSON line says who (section "ledger lock")
    <root>/.prune.lock                 prune.py's own non-blocking lock
    <root>/config.json                 optional backend selection, {"backend": "files"}
    <root>/<task id>/task.json         one task record (indent 2, ensure_ascii off, trailing newline)
    <root>/<task id>/inbox/<n>-...     worker messages; inbox/read/ holds acknowledged ones
    <root>/<task id>/<artifact>        briefs, envelopes, check outputs and logs (paths, see task_dir)
    <root>/journal/<YYYY-MM-DD>.md     controller journal, one "- HH:MM text" line per entry
    <root>/<name>.json                 named records (linear-parents.json, linear-projects.json)
    <root>/watchers/<key>.*            watcher records and PR window events (watch.py, pr_gate.py)
    <root>/.quota-lineage/<sha>.jsonl  lineage execution index (tasks.py keeps its hash chain logic)
    <root>/.owner-index                whose each task is, by the fingerprint of its task.json (section "owner index")

`open()` reads <root>/config.json. An absent file means `files`; any other backend, an unreadable
file or one that is not a JSON object is refused with ConfigError (a ValueError), so a host never
silently falls back to files once a later step has moved it elsewhere.

Where the root is (plan 4.4, decision 17): $COS_STATE_DIR, else the client config's "ledger_root", else
~/.local/state/deskstack/ledger when it is there, else ~/.local/state/chief-of-staff when it is there, else
~/.local/state/deskstack/ledger (where a new ledger starts). A host keeps the old place until the setup step moves
it: first the new path becomes a link to the old directory, then ledger_move.py --apply renames the directory and
leaves the old path as a link to the new one. The two places holding two different directories is an error
(ConfigError), and while the host's client config names a "ledger_root" no store creates a missing root
(RootMissing), so a process that still holds a path from before the move cannot start an empty ledger beside the
real one.

Step M4w adds `SqliteStore` (sqlite_store.py) for a work-boundary host (design 4.3-4.5). The client config
that the cos-ledger-client cookbook renders, ~/.config/cos-ledger/config.json ($COS_LEDGER_CONFIG in tests),
selects it for the ledger root it names ("ledger_root", default the root located as above):

    {"schema": 1, "boundary": "work", "backend": "sqlite", "path": "~/.local/state/cos-ledger/ledger.sqlite3"}

Any other client backend ("files", or "dual", which tasks.py's mirror handles) leaves the root on files, and
a root that is not the config's ledger root (a test ledger) always stays on its own config.json. Every
config read here passes the work boundary guard, which fails closed (ConfigError): boundary "work" runs only
a local backend ("files" or "sqlite") and carries no personal AWS field (function URLs, role ARNs, region,
profile or session name, or any value that names an AWS ARN or endpoint); backend "sqlite" needs boundary
"work", an absolute path and a database file that already exists (open() never creates one; ledger_import.py
--to sqlite: does). Rollback (design 4.5): set the client config's backend to "files", or export
the store with `ledger_export.py --from sqlite:<path> --to files:<dir>` and point COS_STATE_DIR at <dir>.

Step M7 adds remote reads: when the client config (backend "dual") also sets "reads": "remote" for this
root, read_tasks() takes task records from the read function through
ledger_client.RemoteReads, and the files answer whenever it cannot (ledger_client's "Remote reads" section).
The files stay authoritative and every write still goes to them; rollback is to drop "reads".

Step M9 prepares `RemoteStore` (remote_store.py): the service is authoritative for the task record and task.json is
its export. The client config's backend "remote" selects it for the root it names, and only over the in-process test
transport: check_boundary refuses it in every config a host runs with. The authority flip lifts that in a change of
its own.

Step M10 adds content-addressed blobs behind the client config's "blobs" option (section "blobs" at the end):
LocalBlobStore here, the s3 store in ledger_client.py. Without the option nothing changes.

Standard library only; module-level imports stay cheap because watch.py's status runs inside hooks.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import zlib

LEDGER_ROOT = "~/.local/state/deskstack/ledger"   # the ledger's place from plan step D4 on (decision 17)
LEGACY_ROOT = "~/.local/state/chief-of-staff"     # its place before; stays as a link to LEDGER_ROOT after the move
# DEFAULT_ROOT keeps its old value for the callers that compare a root against it (tasks_impl.dual_mirror,
# remote_store): every host that has run a ledger keeps LEGACY_ROOT, as the directory itself or as a link, so the
# path resolves to the real ledger there in every step of the move. A command's root comes from default_root().
DEFAULT_ROOT = LEGACY_ROOT
CONFIG_NAME = "config.json"
BACKENDS = ("files", "sqlite")   # what <root>/config.json may select
# What the client config may select; ledger_client.read_config refuses any other. check_boundary narrows it further:
# sqlite is for boundary work, and remote opens only over the transport of the tests.
CLIENT_BACKENDS = ("files", "sqlite", "dual", "remote")
OWNER_INDEX = ".owner-index"
TASK_ID = re.compile(r"[a-f0-9]{16}")
ITEMS_DIR = "items"            # <root>/items/events.jsonl: the item records (FileStore, "items" below)
ITEM_LOG = "events.jsonl"
ITEM_MIRROR_MODES = ("metadata",)   # the client config's "items": what a personal dual host mirrors of an item
SKILLS_RECORDS_MODES = ("on",)      # the client config's "skills_records": a personal host sends its skills records
SKILLS_RECORDS_BACKENDS = ("dual", "remote")   # the backends with a ledger service to send them to
CLIENT_CONFIG_ENV = "COS_LEDGER_CONFIG"
DEFAULT_CLIENT_CONFIG = "~/.config/cos-ledger/config.json"
WORK_BOUNDARY = "work"
BOUNDARIES = (None, "personal", WORK_BOUNDARY)
LOCAL_BACKENDS = ("files", "sqlite")   # what a work-boundary host may run: nothing leaves the host
# Client config keys that only the personal AWS backend reads (ledger_client.remote_config, design 4.4).
AWS_KEYS = ("urls", "roles", "region", "source_profile", "session_name", "profile", "aws_profile")
# A value naming an AWS ARN or endpoint: IAM role ARNs, Lambda function URLs, any amazonaws.com host.
AWS_VALUE = re.compile(r"arn:aws[a-z-]*:|lambda-url\.|\.on\.aws\b|amazonaws\.com", re.IGNORECASE)


class ConfigError(ValueError):
    """config.json selects a backend this build cannot open, or cannot be read as a JSON object."""


class RootMissing(ConfigError):
    """The ledger root does not exist and may not be created: the host's client config names a "ledger_root"."""


def located_root():
    """The ledger root no setting names: LEDGER_ROOT when it is there, else LEGACY_ROOT when it is there, else
    LEDGER_ROOT; resolved. ConfigError when the two places are two different directories, or when one of them is
    something other than a directory or a link to one (a link that leads nowhere included)."""
    found = []
    for place in (Path(LEDGER_ROOT).expanduser(), Path(LEGACY_ROOT).expanduser()):
        if not os.path.lexists(place):
            continue
        if not place.is_dir():
            raise ConfigError("ledger root %s is neither a directory nor a link to one" % place)
        found.append(place.resolve())
    if len(set(found)) > 1:
        raise ConfigError("two ledger roots: %s and %s are different directories; keep one and make the other a "
                          "link to it (ledger_move.py --check shows the state)" % (LEDGER_ROOT, LEGACY_ROOT))
    return found[0] if found else Path(LEDGER_ROOT).expanduser().resolve()


def default_root():
    """The ledger root, resolved: $COS_STATE_DIR, else configured_root(). A host whose two default places are two
    ledgers runs nothing, whatever it names (located_root's ConfigError)."""
    state = os.environ.get("COS_STATE_DIR")
    if state is None:
        return configured_root()
    located_root()
    return Path(state).expanduser().resolve()


def configured_root(client_config=None):
    """The ledger root apart from $COS_STATE_DIR: the client config's "ledger_root", else located_root(); resolved."""
    located = located_root()
    named = (read_client_config(client_config) or {}).get("ledger_root")
    return Path(named or located).expanduser().resolve()


def aws_fields(config):
    """Where a config carries something of the personal AWS backend: AWS_KEYS at the top level and every
    value (at any depth, keys included) that names an AWS ARN or endpoint; dotted paths, sorted."""
    found = {key for key in AWS_KEYS if key in config}

    def walk(value, where):
        if isinstance(value, dict):
            for key, inner in value.items():
                if AWS_VALUE.search(str(key)):
                    found.add(where + str(key))
                walk(inner, where + str(key) + ".")
        elif isinstance(value, list):
            for index, inner in enumerate(value):
                walk(inner, where + str(index) + ".")
        elif isinstance(value, str) and AWS_VALUE.search(value):
            found.add(where.rstrip("."))

    walk(config, "")
    return sorted(found)


def check_boundary(config, path):
    """Refuse (ConfigError) a config that could route work data off the host (design 4.4, 9.7, C13)."""
    boundary, backend = config.get("boundary"), config.get("backend", "files")
    if boundary not in BOUNDARIES:
        raise ConfigError("ledger config %s: boundary %s is neither \"personal\" nor \"work\""
                          % (path, json.dumps(boundary, ensure_ascii=False)))
    if config.get("ledger_root") and not isinstance(config["ledger_root"], str):
        raise ConfigError("ledger config %s: \"ledger_root\" is a path string, not %s"
                          % (path, json.dumps(config["ledger_root"], ensure_ascii=False)))
    if boundary == WORK_BOUNDARY:
        if backend not in LOCAL_BACKENDS:
            raise ConfigError("ledger config %s: boundary \"work\" runs only a local backend (\"files\" or "
                              "\"sqlite\"), not %s" % (path, json.dumps(backend, ensure_ascii=False)))
        found = aws_fields(config)
        if found:
            raise ConfigError("ledger config %s: boundary \"work\" carries no personal AWS field; found %s"
                              % (path, ", ".join(found)))
    if backend == "sqlite":
        if boundary != WORK_BOUNDARY:
            raise ConfigError("ledger config %s: backend \"sqlite\" is for boundary \"work\"" % path)
        location = config.get("path")
        if not isinstance(location, str) or not Path(location).expanduser().is_absolute():
            raise ConfigError("ledger config %s: backend \"sqlite\" needs an absolute \"path\" (~ allowed)" % path)
    if "items" in config:
        # Decision 18 and plan 4.6: the item mirror runs only where the owner enabled it on a personal dual host;
        # a work config never carries it, whatever its value (decision 21 controller guard).
        if boundary != "personal":
            raise ConfigError("ledger config %s: \"items\" is for boundary \"personal\"; a work host never mirrors "
                              "an item" % path)
        if config["items"] not in ITEM_MIRROR_MODES:
            raise ConfigError("ledger config %s: \"items\" is %s or absent, not %s"
                              % (path, " or ".join(json.dumps(mode) for mode in ITEM_MIRROR_MODES),
                                 json.dumps(config["items"], ensure_ascii=False)))
        if backend != "dual":
            raise ConfigError("ledger config %s: \"items\" needs backend \"dual\"" % path)
    if "skills_records" in config:
        # The same rule as for the item mirror: only a personal host that has a ledger service, and only when enabled.
        if boundary != "personal":
            raise ConfigError("ledger config %s: \"skills_records\" is for boundary \"personal\"; a work host never "
                              "sends a skills record" % path)
        if config["skills_records"] not in SKILLS_RECORDS_MODES:
            raise ConfigError("ledger config %s: \"skills_records\" is %s or absent, not %s"
                              % (path, " or ".join(json.dumps(mode) for mode in SKILLS_RECORDS_MODES),
                                 json.dumps(config["skills_records"], ensure_ascii=False)))
        if backend not in SKILLS_RECORDS_BACKENDS:
            raise ConfigError("ledger config %s: \"skills_records\" needs backend \"dual\" or \"remote\"" % path)
    if backend == "remote" and not _test_service(config, path):
        raise ConfigError("ledger config %s: backend \"remote\" opens only with boundary \"personal\" and transport "
                          "\"inproc\", in the test config that $%s names; no host's ledger service is "
                          "authoritative yet" % (path, CLIENT_CONFIG_ENV))
    blob_settings(config, path)   # M10: a malformed "blobs" option, or s3 blobs outside boundary personal
    return config


def _test_service(config, path):
    """Whether config runs against the in-process service of the tests: never the file every host's config is in."""
    return (config.get("boundary") == "personal" and config.get("transport") == "inproc"
            and bool(os.environ.get(CLIENT_CONFIG_ENV))
            and Path(path).resolve() != Path(DEFAULT_CLIENT_CONFIG).expanduser().resolve())


def _read_object(path, what):
    """The JSON object at path; None when the file (or its directory) is absent; ConfigError otherwise."""
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise ConfigError("%s %s cannot be read: %s" % (what, path, type(error).__name__)) from None
    try:
        config = json.loads(raw)
    except ValueError:
        raise ConfigError("%s %s is not valid JSON" % (what, path)) from None
    if not isinstance(config, dict):
        raise ConfigError("%s %s must be a JSON object" % (what, path))
    return config


def read_config(root):
    """The backend selection in <root>/config.json; {"backend": "files"} when the file is absent."""
    path = Path(root) / CONFIG_NAME
    config = _read_object(path, "ledger config")
    if config is None:
        # No config (or no root yet): files, and the command meets the root exactly as before M2.
        return {"backend": "files"}
    backend = config.get("backend")
    if backend not in BACKENDS:
        raise ConfigError('ledger backend %s in %s is not supported yet; only "files" is'
                          % (json.dumps(backend, ensure_ascii=False), path))
    return check_boundary(config, path)


def client_config_path():
    return Path(os.environ.get(CLIENT_CONFIG_ENV) or DEFAULT_CLIENT_CONFIG).expanduser()


def read_client_config(path=None):
    """The client config (the cos-ledger-client cookbook's file) after the boundary guard; None when absent."""
    path = Path(path) if path is not None else client_config_path()
    config = _read_object(path, "ledger client config")
    return None if config is None else check_boundary(config, path)


def ledger_root_of(config):
    """The ledger root a client config names: its "ledger_root", else located_root(); resolved."""
    return Path(config.get("ledger_root") or located_root()).expanduser().resolve()


def names_ledger_root():
    """Whether the host's client config ($COS_LEDGER_CONFIG, else ~/.config/cos-ledger/config.json) names a
    "ledger_root": then no store creates a missing root (FileStore._make_root_allowed). A client_config that a
    caller passes to open() selects a backend; it does not lift this rule, which guards the host's ledger."""
    return bool((read_client_config() or {}).get("ledger_root"))


def open(root=None, *, client_config=None):  # noqa: A001 - the seam's documented entry point (design 4.4)
    """The store for root (default_root() when None): SqliteStore or RemoteStore when the client config selects its
    backend for this root, else what <root>/config.json selects. The two must agree when both name the backend."""
    root = default_root() if root is None else Path(root)
    config = read_config(root)
    path = Path(client_config) if client_config is not None else client_config_path()
    client = read_client_config(path)
    selected = client.get("backend") if client is not None else None
    if selected in ("sqlite", "remote") and ledger_root_of(client) == root.resolve():
        if (root / CONFIG_NAME).exists() and config.get("backend") != selected:
            raise ConfigError("ledger config %s selects %s but the client config selects %s for this root"
                              % (root / CONFIG_NAME, json.dumps(config.get("backend"), ensure_ascii=False),
                                 json.dumps(selected)))
        config = client
    if config.get("backend") == "sqlite":
        return open_sqlite(root, config)
    if config.get("backend") == "remote":
        return open_remote(root, config, path)
    return FileStore(root)


_REMOTE = {}


def open_remote(root, config, path):
    """RemoteStore over the service that config names. One store per version of the config file and root: it keeps the
    seq each record was read at, which the save that follows in this process needs."""
    info = path.stat()
    key = (str(path), info.st_mtime_ns, info.st_size, str(root.resolve()))
    if key not in _REMOTE:
        _REMOTE[key] = _sibling("remote_store").RemoteStore(root, config)
    return _REMOTE[key]


def open_sqlite(root, config):
    """SqliteStore over config["path"]; its locks and watcher records stay under root. Imported on demand,
    so a files host never loads sqlite3 or the kernel. The database must already exist: only
    `ledger_import.py --to sqlite:<path>` creates one (design 4.5 step 3), so a host whose config flips to
    sqlite before its import fails closed instead of starting an empty ledger beside its file tasks."""
    path = Path(config["path"]).expanduser()
    try:
        present = path.is_file()
    except OSError as error:
        raise ConfigError("ledger sqlite store %s cannot be opened: %s" % (path, error)) from None
    if not present:
        raise ConfigError("ledger sqlite store %s does not exist; create it with ledger_import.py --from <frozen "
                          "copy of the ledger> --to sqlite:%s (design 4.5) or set the client config's backend "
                          "to \"files\"" % (path, path))
    import sys
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import sqlite_store
    try:
        return sqlite_store.SqliteStore(path, FileStore(root))
    except OSError as error:
        raise ConfigError("ledger sqlite store %s cannot be opened: %s" % (path, error)) from None


_READS = {}


def _sibling(name):
    """A module beside this file, importable under -I too (watch.py and the hooks run it that way)."""
    import sys
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    return __import__(name)


def remote_reads(root, client_config=None):
    """ledger_client.RemoteReads when the client config selects "reads": "remote" for this ledger root (design
    13, M7), else None. Cached per config file version and root, so one process keeps one connection and cache
    handle. A config that sets reads but cannot run them (another backend, an unknown value) is refused with
    ConfigError (fail closed); an absent config or reads "files" costs one stat and one small read."""
    path = Path(client_config) if client_config is not None else client_config_path()
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    key = (str(path), info.st_mtime_ns, info.st_size, str(Path(root).resolve()))
    if key not in _READS:
        config = read_client_config(path)
        reads = None
        if config is not None and config.get("reads", "files") != "files":
            client = _sibling("ledger_client")
            try:
                reads = client.open_reads(path, root)
            except client.ConfigError as error:
                raise ConfigError(str(error)) from None
        _READS[key] = reads
    return _READS[key]


def open_items(root=None, *, client_config=None, clock=None, rng=None):
    """ledger_core.ItemLedger over the store open() returns for root: the item records beside the tasks.

    The client's item mirror (ledger_client.Mirror.item_saved) rides along only when the client config sets
    "items" for this ledger root (check_boundary allows it only with boundary "personal" and backend "dual");
    item_saved itself sends nothing unless the work-host overlay counts this host as personal. Without "items"
    nothing of an item leaves the host."""
    store = open(root, client_config=client_config)
    path = Path(client_config) if client_config is not None else client_config_path()
    config = read_client_config(path)
    on_saved = None
    if config is not None and "items" in config and ledger_root_of(config) == Path(store.root).resolve():
        client = _sibling("ledger_client")
        try:
            on_saved = client.Mirror(client.read_config(path)).item_saved
        except client.ConfigError as error:
            raise ConfigError(str(error)) from None
    items = FileItemLog(store) if isinstance(store, FileStore) else store
    return _sibling("ledger_core").ItemLedger(items, clock=clock, rng=rng, on_saved=on_saved)


def read_tasks(store, command=None, **options):
    """Every task of the ledger in path order (FileStore.iter_tasks's order and options): from the read function
    when remote reads are selected for the store's root and it answers, else from the store's files."""
    reads = remote_reads(store.root) if type(store) is FileStore else None
    if reads is not None:
        stats = {}

        def scan():   # run by the read while the service answers its first request
            stats.update(task_dir_stats(store.root))
            return stats
        try:
            found = reads.tasks(None, command=command, scan=scan)
        except reads.Fallback:
            pass
        else:
            ids = sorted(stats)
            # The records the read parsed from their task.json (fingerprint-checked) equal what task_file parses,
            # as long as the files are read as UTF-8.
            local, reads.local_records = reads.local_records, {}   # the records go to the caller; the reader keeps none
            local = local if options.get("encoding") is None and _reads_utf8() else {}
            return [task for task in (found[task_id] if task_id in found else local[task_id] if task_id in local
                                      else task_file(store, task_id, **options) for task_id in ids)
                    if task is not None]
    return list(store.iter_tasks(**options))


def _reads_utf8():
    """Whether open() without an encoding reads UTF-8 here, as RemoteReads decodes task.json."""
    import locale
    return sys.flags.utf8_mode or locale.getpreferredencoding(False).lower().replace("-", "") == "utf8"


def task_file(store, task_id, encoding=None, skip_unreadable=False, ordered=True):
    """One task read from its file as iter_tasks reads it: for a task the service does not know."""
    try:
        return json.loads((store.root / task_id / "task.json").read_text(encoding=encoding))
    except (OSError, ValueError):
        if skip_unreadable:
            return None
        raise


def plain_directory(path, create=False):
    """path itself and every ancestor must be a plain directory; with create, missing ones are made 0700."""
    path = Path(path).absolute()
    for parent in [*reversed(path.parents), path]:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if not create:
                raise
            parent.mkdir(mode=0o700)
            info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('directory is not a plain directory: ' + str(parent))
    return path


@contextlib.contextmanager
def directory_fd(path, create=False):
    """Open an absolute directory by descriptor traversal, refusing symlinks.

    With `create`, the last component is created (0700) when missing.
    Yields None when the directory does not exist and was not to be created.
    """
    descriptors = []
    try:
        directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        descriptors.append(directory)
        parts = path.parts[1:]
        for index, part in enumerate(parts):
            if create and index == len(parts) - 1:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            try:
                directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                                    os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
            except FileNotFoundError:
                yield None
                return
            except OSError:
                raise ValueError(f"{path} must be a real directory, not a link or file") from None
            descriptors.append(directory)
        yield directory
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def atomic_json(path, data, prefix, *, indent=None, encoding=None, fsync=False, make_parent=False):
    """Write data as JSON plus a newline to a temporary file beside path, then rename it over path."""
    import tempfile
    if make_parent:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as stream:
            json.dump(data, stream, ensure_ascii=False, indent=indent)
            stream.write("\n")
            if fsync:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Inbox:
    """One task's unread inbox, held open by descriptor for one listing (tasks.py inbox)."""

    def __init__(self, fd):
        self.fd = fd

    def names(self):
        return os.listdir(self.fd)

    def read(self, name, limit):
        """(bytes, None), or (None, reason) for an entry that is not a readable regular file of at most
        limit bytes. Raises FileNotFoundError when the entry left the inbox meanwhile."""
        info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return None, "not a regular file"
        if info.st_size > limit:
            return None, "exceeds %d KiB" % (limit // 1024)
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC |
                                 os.O_NOCTTY, dir_fd=self.fd)
        except OSError:
            return None, "cannot be opened as a regular file"
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None, "not a regular file"
            data = os.read(descriptor, limit + 1)
        finally:
            os.close(descriptor)
        if len(data) > limit:
            return None, "exceeds %d KiB" % (limit // 1024)
        return data, None


def task_dir_names(root):
    """The names of root's entries that hold a task.json, in directory order: what root.glob("*/task.json") finds,
    from one listing of root and one lstat per entry. Python 3.12's glob lists every task directory as well, which
    took 8-25 s against 0.6-1.3 s for 1,100 tasks on a loaded controller host."""
    try:
        names = os.listdir(root)
    except OSError:   # glob finds nothing there either
        return
    for name in names:
        if os.path.lexists(os.path.join(root, name, "task.json")):
            yield name


def task_dir_stats(root):
    """{name: os.lstat of <root>/<name>/task.json} for task_dir_names(root): the same entries, with the lstat
    that found each, which a remote read checks its cached records against instead of lstat-ing again."""
    try:
        names = os.listdir(root)
    except OSError:
        return {}
    found = {}
    for name in names:
        try:
            found[name] = os.lstat(os.path.join(root, name, "task.json"))
        except OSError:   # what lexists calls absent
            pass
    return found


# --- owner index ---------------------------------------------------------------------------------------------
#
# <root>/.owner-index lets `tasks.py list --owner` open only that owner's task files. It is a head line and one line
# per task, "<crc32 of the rest> <task id> <fingerprint> <owner as JSON>"; the last line of a task counts. The task
# files stay the source of truth: a line speaks for a task only while an lstat of its task.json gives the fingerprint
# that the file had when its owner was read from it. No cheaper check would do. A process that writes another owner
# into a task.json changes nothing but that file (no mtime or entry count of the root, no counter kept by save_task),
# so every task is lstat-ed, which takes some 15 ms for 1,130 tasks; opening and parsing them takes 350.
#
# The index decides only when it accounts for every task the root holds. Anything else (a file or line that is absent,
# torn, damaged or of another version, a changed or new task.json, one that is no regular file or that tasks.py would
# refuse) leaves the answer to the full read. save_task appends the line of the task it wrote; `list` writes the file,
# and repairs it after a full read, under the ledger lock it holds anyway. Both are best effort: a line that was lost
# costs a full read, never a wrong answer. The read-only commands leave it alone, as they leave every ledger file.
# Like every fingerprint here, it cannot see two kinds of write that keep the size of a task.json: one made in place
# within one clock tick (1 ms on the controller host) of the read that made the line, and one made through an
# mmap that stayed open, which may leave the times as they were. Nothing in this code does either.

INDEX_HEAD = b"cos-owner-index 1"
INDEX_SPARE = 1000   # superseded lines the index may hold before a list writes it anew
LINEAR_ID = re.compile(r"[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*")


def index_fingerprint(info):
    return b"%d %d %d %d %d" % (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def index_owner(owner):
    return json.dumps(owner).encode("ascii")


def listable(task):
    """Whether `list` for another owner passes over this record: a str owner, and Linear ids tasks.py accepts."""
    if not isinstance(task, dict) or not isinstance(task.get("owner"), str):
        return False
    link = task.get("linear")
    return not link or isinstance(link, dict) and all(
        isinstance(link.get(key), str) and LINEAR_ID.fullmatch(link[key]) for key in ("child", "parent"))


def index_line(root, task_id):
    """The index line of a task, its owner and fingerprint taken through one descriptor; None when its task.json
    cannot have one."""
    try:
        descriptor = os.open(os.path.join(root, task_id, "task.json"),
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                return None
            task = json.loads(stream.read().decode("utf-8"))
            found = index_fingerprint(os.fstat(descriptor))
    except (OSError, ValueError):
        return None
    if found != index_fingerprint(before) or not listable(task):
        return None
    body = b" ".join((task_id.encode("ascii"), found, index_owner(task["owner"])))
    return b"%08x " % zlib.crc32(body) + body


def read_index(root):
    """({task id: its last good line}, the number of lines) of the owner index; ({}, 0) when there is none."""
    try:
        descriptor = os.open(os.path.join(root, OWNER_INDEX),
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return {}, 0
            head, *lines = stream.read().split(b"\n")
    except OSError:
        return {}, 0
    if head != INDEX_HEAD:
        return {}, 0
    found = {}
    for line in lines:
        if line[:9] == b"%08x " % zlib.crc32(line[9:]):
            found[line[9:25].decode("ascii", "replace")] = line
    return found, len(lines)


# --- ledger lock ---------------------------------------------------------------------------------------------
#
# The lock is a flock on <root>/.lock, so the kernel drops it when its holder ends, however that happens. The text in
# the file never decides who holds it. It is there for people and for the error of a command that gave up its wait:
# {"pid": 123, "command": "tasks.py worker-start", "held_since": "2026-01-02T03:04:05+00:00"}. The holder writes it
# after it got the lock and empties the file before it lets go. A crashed holder leaves its line, which the next one
# overwrites. A reader (shared lock) writes nothing: it may not change any ledger file.

LOCK_SECONDS = 300   # longer than any command should hold it: a worker-start may wait 60 s and then 35 s under it
LOCK_RECORD_LIMIT = 4096
SUBCOMMAND = re.compile(r"[a-z][a-z0-9-]{0,39}")


class LockBusy(TimeoutError):
    """Another process held the ledger lock for all of LOCK_SECONDS; the text names it when it left a record."""


def lock_record():
    """The line of this process. Of its arguments only a subcommand is kept: the others may be anybody's text."""
    command = " ".join([os.path.basename(sys.argv[0]), *filter(SUBCOMMAND.fullmatch, sys.argv[1:2])])
    record = {"pid": os.getpid(), "command": command,
              "held_since": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}
    return (json.dumps(record) + "\n").encode("ascii")


def lock_holder(descriptor):
    """Who holds the lock, for an error text: the recorded process if it is alive, else what can be said without one."""
    try:
        record = json.loads(os.pread(descriptor, LOCK_RECORD_LIMIT, 0))
        pid, command, since = record["pid"], record["command"], record["held_since"]
        if type(pid) is int and pid > 0:
            with contextlib.suppress(PermissionError):   # alive, and another user's
                os.kill(pid, 0)
            return "pid %d (%s) since %s" % (pid, command, since)
    except (OSError, OverflowError, ValueError, KeyError, TypeError):
        pass
    return "a process that left no record there (a reader, or a program that does not write one)"


def take_lock(stream, kind, path):
    """flock(stream, kind) for the lock file at path, or LockBusy after LOCK_SECONDS.

    A free lock is taken at once. For a busy one a thread waits in flock itself. A loop over LOCK_NB would not queue:
    it could miss every moment the lock is free until its time is up. The thread locks a duplicate of the descriptor,
    and the two share one lock. A caller that gives up closes its own, so a lock that comes later goes when the thread
    closes the last one."""
    import fcntl
    try:
        fcntl.flock(stream, kind | fcntl.LOCK_NB)
        return
    except BlockingIOError:
        pass
    import threading
    duplicate, failed = os.dup(stream.fileno()), []

    def wait():
        try:
            fcntl.flock(duplicate, kind)
        except OSError as error:
            failed.append(error)
        finally:
            os.close(duplicate)

    waiting = threading.Thread(target=wait, name="ledger-lock", daemon=True)
    waiting.start()
    waiting.join(LOCK_SECONDS)
    if waiting.is_alive():
        raise LockBusy("the ledger lock %s stayed busy for %g seconds; it is held by %s"
                       % (path, LOCK_SECONDS, lock_holder(stream.fileno())))
    if failed:
        raise failed[0]


class FileStore:
    """Today's file ledger under one root directory."""

    backend = "files"

    def __init__(self, root):
        self.root = Path(root)

    def _make_root_allowed(self):
        """Before a write that would create a missing root: allowed only while the host's client config names no
        "ledger_root" (plan 4.4). RootMissing otherwise, so a path held from before a move never starts a ledger."""
        if self.root.is_dir() or not names_ledger_root():
            return
        raise RootMissing("ledger root %s does not exist, and no ledger root is created while the client config "
                          "names a ledger_root; make it with mkdir -m 700 if it is meant to be a new ledger"
                          % self.root)

    # --- locks -----------------------------------------------------------------

    @contextlib.contextmanager
    def lock(self):
        """Exclusive ledger lock for a command; creates the root (0700 parents) and .lock (0600). LockBusy when it
        stays busy for LOCK_SECONDS."""
        import fcntl
        self._make_root_allowed()
        plain_directory(self.root, create=True)
        fd = os.open(self.root / '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as lock:
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise ValueError('ledger lock must be a regular file')
            os.chmod(lock.name, 0o600)
            take_lock(lock, fcntl.LOCK_EX, self.root / ".lock")
            with contextlib.suppress(OSError):   # a full disk must not stop a command that writes nothing else
                os.ftruncate(lock.fileno(), 0)
                os.pwrite(lock.fileno(), lock_record(), 0)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    os.ftruncate(lock.fileno(), 0)

    def lock_exists(self):
        return (self.root / ".lock").exists()

    @contextlib.contextmanager
    def shared_lock(self):
        """Shared lock for a read-only sweep; never creates or chmods .lock (absent: FileNotFoundError). LockBusy
        when it stays busy for LOCK_SECONDS."""
        import fcntl
        with (self.root / ".lock").open("r") as lock:
            take_lock(lock, fcntl.LOCK_SH, self.root / ".lock")
            yield

    def try_prune_lock(self):
        """prune.py's lock file object, held until it is closed or the process exits; None when busy."""
        import fcntl
        self._make_root_allowed()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = (self.root / ".prune.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return None
        return lock

    # --- task records ----------------------------------------------------------

    def task_path(self, task_id):
        if not TASK_ID.fullmatch(task_id):
            raise ValueError("invalid task ID")
        return self.root / task_id / "task.json"

    def task_dir(self, task_id):
        """The task's directory: its record, inbox and artifact files (briefs, envelopes, checks, logs)."""
        return self.task_path(task_id).parent

    def entry_dir(self, name):
        """<root>/<name> for a name from task_names() or a stored task id; not validated."""
        return self.root / name

    def read_task(self, task_id):
        return json.loads(self.task_path(task_id).read_text(encoding="utf-8"))

    def save_task(self, task):
        path = self.task_path(task["id"])
        path.parent.mkdir(mode=0o700, exist_ok=True)
        atomic_json(path, task, ".task-", indent=2, encoding="utf-8", fsync=True)
        self._index_saved(task["id"])

    def _index_saved(self, task_id):
        """Append the saved task's line to the owner index, if there is one: only `list` creates it, whole."""
        with contextlib.suppress(OSError):
            descriptor = os.open(self.root / OWNER_INDEX, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW |
                                 os.O_NONBLOCK | os.O_CLOEXEC)
            try:
                line = index_line(self.root, task_id)
                if line is not None and stat.S_ISREG(os.fstat(descriptor).st_mode):
                    os.write(descriptor, b"\n" + line + b"\n")   # on a line of its own even after a torn one
            finally:
                os.close(descriptor)

    def owner_tasks(self, owner):
        """The owner's tasks, parsed, in path order, opening no other task's file; None when the owner index does
        not account for every task: then the caller reads them all and calls repair_index."""
        if not _reads_utf8():   # the index read the files as UTF-8; iter_tasks would not
            return None
        found, lines = read_index(self.root)
        stats = task_dir_stats(self.root) if found else {}
        if lines > 2 * len(stats) + INDEX_SPARE or not stats:
            return None
        wanted, mine = index_owner(owner), []
        for name, info in stats.items():
            start = b"%b %b " % (name.encode("utf-8", "surrogateescape"), index_fingerprint(info))
            line = found.get(name, b"")
            if not line.startswith(start, 9):
                return None
            if line[9 + len(start):] == wanted:
                mine.append(name)
        import gc
        collecting, tasks = gc.isenabled(), []
        gc.disable()   # parsing makes many objects and frees none
        try:
            for name in sorted(mine):
                with io.open(os.path.join(self.root, name, "task.json"), "rb") as stream:
                    tasks.append(json.loads(stream.read().decode("utf-8")))
        except (OSError, ValueError):
            return None   # it changed since its lstat: the full read answers, or fails, as ever
        finally:
            if collecting:
                gc.enable()
        return tasks

    def repair_index(self):
        """Write the owner index anew, reading only the task files it does not account for. Best effort."""
        found, _ = read_index(self.root)
        lines = [INDEX_HEAD]
        for name, info in task_dir_stats(self.root).items():
            line = found.get(name, b"")
            if TASK_ID.fullmatch(name) and not line.startswith(
                    b"%b %b " % (name.encode("ascii"), index_fingerprint(info)), 9):
                line = index_line(self.root, name)
            if line:
                lines.append(line)
        temporary = self.root / (OWNER_INDEX + ".tmp")   # one name: the ledger lock allows one writer, and a killed
        with contextlib.suppress(OSError):               # one leaves nothing that the next does not overwrite
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW |
                                 os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    os.fchmod(descriptor, 0o600)   # O_CREAT leaves the mode of a file that was there
                    stream.write(b"\n".join(lines) + b"\n")
                os.replace(temporary, self.root / OWNER_INDEX)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary)

    def iter_tasks(self, encoding=None, skip_unreadable=False, ordered=True):
        """Every parsed <root>/*/task.json, in path order unless ordered is False (directory order, for a
        search that stops at its first match)."""
        names = task_dir_names(self.root)
        for name in sorted(names) if ordered else names:
            path = self.root / name / "task.json"
            if not skip_unreadable:
                yield json.loads(path.read_text(encoding=encoding))
                continue
            try:
                task = json.loads(path.read_text(encoding=encoding))
            except (OSError, ValueError):
                continue
            yield task

    def task_dirs(self):
        """Every directory holding a task.json, in path order."""
        return [self.root / name for name in sorted(task_dir_names(self.root))]

    def task_names(self):
        """sorted(os.listdir(root)): every entry, task or not; raises OSError when root is unreadable."""
        return sorted(os.listdir(self.root))

    def has_task(self, name):
        return (self.root / name / "task.json").is_file()

    def read_task_bytes(self, name):
        """The raw bytes of <root>/<name>/task.json; raises OSError."""
        return (self.root / name / "task.json").read_bytes()

    def read_task_text(self, name, encoding=None):
        return (self.root / name / "task.json").read_text(encoding=encoding)

    def has_artifact(self, name, file_name):
        return (self.root / name / file_name).exists()

    def write_artifact_text(self, name, file_name, text):
        (self.root / name / file_name).write_text(text, encoding="utf-8")

    # --- named records -----------------------------------------------------------

    def read_records(self, name):
        path = self.root / name
        return json.loads(path.read_text()) if path.exists() else {}

    def save_records(self, name, records):
        atomic_json(self.root / name, records, ".linear-", indent=2, fsync=True)

    def root_path(self, name):
        """A file or directory directly under the root that is not a task (reports, takeover runs)."""
        return self.root / name

    def read_root_text(self, name, encoding="utf-8"):
        return (self.root / name).read_text(encoding=encoding)

    def replace_root_text(self, name, text):
        """Write <root>/<name>.tmp, then rename it over <root>/<name>."""
        path = self.root / name
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(text)
        os.replace(temporary, path)
        return path

    # --- journal -----------------------------------------------------------------

    def append_journal(self, day, entry):
        """Append one entry to journal/<day> (0600, created on first use); returns the file's path."""
        with directory_fd(self.root / "journal", create=True) as journal_fd:
            descriptor = os.open(day, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW |
                                 os.O_CLOEXEC | os.O_NONBLOCK, 0o600, dir_fd=journal_fd)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError("the journal file must be a regular file")
                os.write(descriptor, entry.encode("utf-8"))
            finally:
                os.close(descriptor)
        return self.root / "journal" / day

    # --- inbox ---------------------------------------------------------------------

    @contextlib.contextmanager
    def inbox(self, name):
        """The task's unread inbox as an Inbox, or None when it has none (symlinks refused)."""
        with directory_fd(self.root / name / "inbox") as inbox_fd:
            yield None if inbox_fd is None else Inbox(inbox_fd)

    def ack_inbox(self, name, entry):
        """Move one unread inbox entry into inbox/read/ by rename; never opens or follows it."""
        with directory_fd(self.root / name / "inbox") as inbox_fd:
            if inbox_fd is None:
                raise ValueError("the task has no inbox")
            try:
                os.stat(entry, dir_fd=inbox_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise ValueError("no such unread inbox entry") from None
            try:
                os.mkdir("read", mode=0o700, dir_fd=inbox_fd)
            except FileExistsError:
                pass
            try:
                read_fd = os.open("read", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                  dir_fd=inbox_fd)
            except OSError:
                raise ValueError("inbox/read must be a real directory") from None
            try:
                try:
                    os.stat(entry, dir_fd=read_fd, follow_symlinks=False)
                    raise ValueError("inbox/read already holds an entry with this name")
                except FileNotFoundError:
                    pass
                os.rename(entry, entry, src_dir_fd=inbox_fd, dst_dir_fd=read_fd)
            finally:
                os.close(read_fd)

    def inbox_names(self, name):
        """sorted(os.listdir(<root>/<name>/inbox)) by path (watch.py's view); raises OSError."""
        return sorted(os.listdir(self.root / name / "inbox"))

    def read_inbox_file(self, name, entry, limit):
        """At most limit + 1 bytes of one inbox entry opened by path without following a final symlink;
        None when it cannot be opened or is not a regular file (watch.py's view)."""
        try:
            descriptor = os.open(self.root / name / "inbox" / entry, os.O_RDONLY | os.O_NOFOLLOW |
                                 os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY)
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
            return os.read(descriptor, limit + 1)
        finally:
            os.close(descriptor)

    # --- watchers ------------------------------------------------------------------

    def watcher_path(self, name):
        return self.root / "watchers" / name

    def read_watcher(self, name, default):
        try:
            return json.loads(self.watcher_path(name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def read_watcher_bytes(self, name):
        return self.watcher_path(name).read_bytes()

    def write_watcher(self, name, data):
        """Atomic private write (watchers/ is created 0700)."""
        self._make_root_allowed()
        path = self.watcher_path(name)
        atomic_json(path, data, "." + path.name + ".", encoding="utf-8", make_parent=True)

    def remove_watcher(self, name):
        try:
            self.watcher_path(name).unlink()
        except FileNotFoundError:
            pass

    def append_watcher(self, name, line):
        """Append one line (bytes) to watchers/<name>, created 0600 with its directory 0700."""
        self._make_root_allowed()
        directory = self.root / "watchers"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(directory / name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW |
                             os.O_CLOEXEC, 0o600)
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)

    # --- lineage -----------------------------------------------------------------------

    def lineage_dir(self):
        """Directory of the lineage execution index; tasks.py owns its hash-chain reads and appends."""
        return self.root / ".quota-lineage"


# --- items (unified ledger, plan section 4.2) ------------------------------------------------------------
#
# <root>/items/events.jsonl holds every item event, one compact JSON line each (model.event_doc), appended under the
# ledger lock and never rewritten. Each line is validated before it is written (GT01) and only appended (GT02):
# FileItemLog offers no way to change or remove one. It is a class of its own, not FileStore methods, so that every
# FileStore method stays assigned to the service or the files (remote_store) and the task commands keep their surface.

class FileItemLog:
    """The item records of a files ledger: <store.root>/items/events.jsonl under store.lock()."""

    def __init__(self, store):
        self.store = store
        self.root = store.root
        self._writer = None   # the thread that holds lock() through this object

    @contextlib.contextmanager
    def lock(self):
        import threading
        with self.store.lock():
            self._writer = threading.get_ident()
            try:
                yield
            finally:
                self._writer = None

    def item_log_lines(self):
        """The lines of <root>/items/events.jsonl, each with its newline; [] when there is none. A log whose last
        line has no newline (a torn append) is refused (ValueError), never read past.

        Reads take no lock, and a filesystem may show an append in parts. So a reader that finds the last line
        unfinished reads again under the shared lock, which it gets when the append is done. The thread that holds
        lock() has no append to wait for."""
        import threading
        data = self._log_bytes()
        if data and not data.endswith(b"\n") and self._writer != threading.get_ident():
            with contextlib.suppress(FileNotFoundError, PermissionError):   # no lock to wait for: refused below
                with self.store.shared_lock():
                    data = self._log_bytes()
        if data and not data.endswith(b"\n"):
            raise ValueError("the item log %s ends in a torn line" % (self.root / ITEMS_DIR / ITEM_LOG))
        return data.decode("utf-8").splitlines(keepends=True)

    def _log_bytes(self):
        with directory_fd(self.root / ITEMS_DIR) as items_fd:
            if items_fd is None:
                return b""
            try:
                descriptor = os.open(ITEM_LOG, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                     dir_fd=items_fd)
            except FileNotFoundError:
                return b""
            except OSError:
                raise ValueError("the item log must be a regular file") from None
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError("the item log must be a regular file")
                return stream.read()

    def item_events(self, item_id=None):
        """Every item event in log order, or one item's in seq order."""
        events = [json.loads(line) for line in self.item_log_lines()]
        return events if item_id is None else [event for event in events if event["item_id"] == item_id]

    def append_item_event(self, event, expected_seq):
        """Append one item event; the caller holds lock(). ValueError unless the event is valid (model) and the
        item is still at expected_seq in the log."""
        model = _sibling("ledger_model")
        model.validate_item_event(event)
        held = [row for row in self.item_events() if row["item_id"] == event["item_id"]]
        if len(held) != expected_seq or event["seq"] != expected_seq + 1:
            raise ValueError("item %s is at seq %d, not %d" % (event["item_id"], len(held), expected_seq))
        model.apply_item(model.project_item(held), event)
        line = (model.event_doc(event) + "\n").encode("utf-8")
        with directory_fd(self.root / ITEMS_DIR, create=True) as items_fd:
            descriptor = os.open(ITEM_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC |
                                 os.O_NONBLOCK, 0o600, dir_fd=items_fd)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError("the item log must be a regular file")
                written = 0
                while written < len(line):   # a short write would leave a torn line, which readers refuse
                    written += os.write(descriptor, line[written:])
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


# --- blobs (ledger design sections 4.1 K4, 4.3, 5.2, 13 step M10) ------------------------------------
#
# Inert unless the client config (the cos-ledger-client cookbook's file, $COS_LEDGER_CONFIG in tests) carries the
# "blobs" option; without it no blob is written or read and every command behaves as before M10. The option:
#
#     "blobs": {"store": "local", "dir": "~/.local/state/cos-ledger/blobs", "limit": <bytes>}   any host, work hosts
#     "blobs": {"store": "s3", "limit": <bytes>}                       personal hosts, through the ledger service
#
# "dir" defaults to ~/.local/state/cos-ledger/blobs and "limit" to BLOB_LIMIT (64 MiB, D0:383), which it may only
# lower. "s3" needs boundary "personal"; the work boundary runs only the local store (design 4.3, C13). The option
# applies to the ledger root the config names ("ledger_root"), like the dual mirror. The files are still written:
# a blob is a content-addressed copy, so removing the option is the rollback.
#
# A blob is named by its sha256 and referenced as `blob:sha256:<64 hex>`. The local store keeps it at
# <dir>/sha256/<aa>/<sha256> (0600, directories 0700). Reads are refused, never served, when the key is not a
# sha256 (path traversal), a component is a symlink, the object is not a regular file, exceeds the limit or does
# not hash to its name. Each refusal is a named guard below, so a test can remove it and watch the case pass.

BLOB_REF = re.compile(r"blob:sha256:([0-9a-f]{64})")
BLOB_SHA = re.compile(r"[0-9a-f]{64}")
BLOB_LIMIT = 64 * 1024 * 1024
BLOB_STORES = ("local", "s3")
BLOB_KEYS = frozenset({"store", "dir", "limit"})
DEFAULT_BLOB_DIR = "~/.local/state/cos-ledger/blobs"
# Every directory and object of the local store is opened without following a symlink.
BLOB_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
BLOB_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY


class BlobError(ValueError):
    """A blob that is refused: never stored or served partly, unverified or from outside the store."""


class BlobMissing(BlobError):
    """No blob with this sha256 is stored."""


def blob_ref(sha256):
    return "blob:sha256:" + blob_key(sha256)


def parse_blob_ref(value):
    """The sha256 a `blob:sha256:<hex>` reference names, or None for any other value."""
    match = BLOB_REF.fullmatch(value) if isinstance(value, str) else None
    return match.group(1) if match else None


def blob_key(sha256):
    """Guard: a blob key is exactly 64 lowercase hex digits, so it can never name a path outside the store."""
    if not isinstance(sha256, str) or not BLOB_SHA.fullmatch(sha256):
        raise BlobError("blob key must be a sha256 hex digest")
    return sha256


def blob_within_limit(size, limit):
    """Guard: refuse an object larger than the store's limit before reading it."""
    if size > limit:
        raise BlobError("blob exceeds the %d byte limit" % limit)


def blob_verified(data, sha256):
    """Guard: the bytes must hash to the name they are stored under (a corrupt object is refused)."""
    import hashlib
    if hashlib.sha256(data).hexdigest() != sha256:
        raise BlobError("blob content does not match its sha256")
    return data


def blob_settings(config, path="ledger client config"):
    """config["blobs"] checked, or None when the option is unset. Raises ConfigError for a malformed option."""
    blobs = config.get("blobs")
    if blobs is None:
        return None
    if not isinstance(blobs, dict):
        raise ConfigError("ledger config %s: \"blobs\" must be a JSON object" % path)
    unknown = sorted(set(blobs) - BLOB_KEYS)
    if unknown:
        raise ConfigError("ledger config %s: unknown \"blobs\" field %s" % (path, ", ".join(unknown)))
    store = blobs.get("store")
    if store not in BLOB_STORES:
        raise ConfigError("ledger config %s: blobs store %s is neither \"local\" nor \"s3\""
                          % (path, json.dumps(store, ensure_ascii=False)))
    limit = blobs.get("limit", BLOB_LIMIT)
    if type(limit) is not int or not 1 <= limit <= BLOB_LIMIT:
        raise ConfigError("ledger config %s: blobs limit must be an integer from 1 to %d" % (path, BLOB_LIMIT))
    if store == "s3":
        if config.get("boundary") != "personal":
            raise ConfigError("ledger config %s: blobs store \"s3\" needs boundary \"personal\"" % path)
        if "dir" in blobs:
            raise ConfigError("ledger config %s: blobs store \"s3\" takes no \"dir\"" % path)
        return {"store": "s3", "limit": limit}
    directory = blobs.get("dir", DEFAULT_BLOB_DIR)
    if not isinstance(directory, str) or not Path(directory).expanduser().is_absolute():
        raise ConfigError("ledger config %s: blobs dir must be an absolute path (~ allowed)" % path)
    return {"store": "local", "dir": directory, "limit": limit}


def open_blobs(config, **remote):
    """The blob store config selects (blob_settings), or None when the option is unset. The s3 store loads
    ledger_client on demand, so the local store (and a work-boundary host) never imports the network modules."""
    settings = blob_settings(config)
    if settings is None:
        return None
    if settings["store"] == "local":
        return LocalBlobStore(settings["dir"], settings["limit"])
    import sys
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import ledger_client
    return ledger_client.open_blob_store(config, **remote)


def read_regular(path, limit, roots=None):
    """The bytes of the regular file at path (resolved once, then opened by descriptor without following a
    symlink at any level), at most limit of them; BlobError for anything else. With roots, the resolved path must
    lie inside one of them (main's containment rule for evidence), else BlobError."""
    resolved = Path(path).resolve(strict=True)
    if roots is not None and not any(resolved.is_relative_to(Path(root)) for root in roots):
        raise BlobError("blob source must be a regular file inside the task directory or the attempt's checkout "
                        "or work root: %s" % resolved)
    with directory_fd(resolved.parent) as parent:
        if parent is None:
            raise BlobError("blob source directory vanished: %s" % resolved.parent)
        try:
            descriptor = os.open(resolved.name, BLOB_FILE_FLAGS, dir_fd=parent)
        except OSError:
            raise BlobError("blob source is not a regular file: %s" % resolved) from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise BlobError("blob source is not a regular file: %s" % resolved)
        blob_within_limit(info.st_size, limit)
        data = _read_at_most(descriptor, limit + 1)
    finally:
        os.close(descriptor)
    blob_within_limit(len(data), limit)
    return data


def _read_at_most(descriptor, count):
    chunks, left = [], count
    while left > 0:
        chunk = os.read(descriptor, min(left, 1 << 20))
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


BLOB_PROVENANCE = "blob-refs-%d.jsonl"   # in the task directory, one line per `inbox.py blob` of that attempt
BLOB_PROVENANCE_LIMIT = 256 * 1024


def record_provenance(task_fd, attempt, entry):
    """Append one provenance line ({"sha256", "file", "nonce", "at"}) to blob-refs-<attempt>.jsonl in the task
    directory open at task_fd (0600, never through a link)."""
    descriptor = os.open(BLOB_PROVENANCE % attempt, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW |
                         os.O_CLOEXEC | os.O_NONBLOCK, 0o600, dir_fd=task_fd)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise BlobError("the blob provenance file must be a regular file")
        os.write(descriptor, (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        os.close(descriptor)


def provenance_shas(task_dir, attempt, nonce, roots=None):
    """The sha256s `inbox.py blob` recorded for this attempt and nonce after its containment check; an absent,
    linked, oversize or unreadable file gives none. With roots, an entry counts only when the source path it
    records lies inside one of them (the reader checks containment again rather than trust the writer)."""
    try:
        with directory_fd(Path(task_dir).absolute()) as directory:
            if directory is None:
                return set()
            descriptor = os.open(BLOB_PROVENANCE % attempt, BLOB_FILE_FLAGS, dir_fd=directory)
    except (OSError, ValueError):
        return set()
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > BLOB_PROVENANCE_LIMIT:
            return set()
        raw = _read_at_most(descriptor, BLOB_PROVENANCE_LIMIT)
    finally:
        os.close(descriptor)
    found = set()
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not (isinstance(entry, dict) and entry.get("nonce") == nonce and
                BLOB_SHA.fullmatch(str(entry.get("sha256")))):
            continue
        source = entry.get("file")
        if roots is not None and not (isinstance(source, str) and Path(source).is_absolute() and
                                      any(Path(source).is_relative_to(Path(root)) for root in roots)):
            continue
        found.add(entry["sha256"])
    return found


def contained_blob_shas(task, task_dir, roots=None):
    """The blobs a reference of the task's live attempt may name (review B2): what the task record already holds
    as contained evidence (task_evidence: check outputs, receive copies, earlier references) and what
    `inbox.py blob` stored for this attempt after its containment check (provenance_shas)."""
    found = {sha for _what, sha in task_evidence(task) if isinstance(sha, str)}
    attempts = task.get("attempts") or []
    if attempts:
        found |= provenance_shas(task_dir, len(attempts), attempts[-1].get("nonce"), roots)
    return found


def task_blob_shas(task):
    """Every sha256 a task record can name a blob by: any 64-hex string in it (check sha256s, envelope sha256s,
    receive blob records) and every blob reference inside a string. Over-inclusive on purpose: the blob sweep
    keeps whatever this names."""
    found = set()

    def walk(value):
        if isinstance(value, str):
            if BLOB_SHA.fullmatch(value):
                found.add(value)
            elif "blob:sha256:" in value:
                found.update(m.group(1) for m in BLOB_REF.finditer(value))
        elif isinstance(value, dict):
            for key, item in value.items():
                walk(key)
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(task)
    return found


def item_store_blob_shas(ledger):
    """On an item-store ledger (SqliteStore: a work host after M4w), every sha256 a FILE# item (imported evidence,
    ledger_import.py) or a BLOB# item (BLOB#<sha256>/META) names; the C10 export (ledger_export.py) restores FILE#
    files from the same blob directory, so the sweep must keep them. None for a files ledger. Raises when the
    store cannot be read, so the sweep stops instead of deleting what it could not check."""
    items = getattr(ledger, "items", None)
    connection = getattr(items, "connection", None)
    if items is None:
        return None
    if connection is None:
        raise BlobError("the ledger's item store cannot be scanned for FILE#/BLOB# items")
    found = set()
    rows = connection.execute("SELECT pk, sk, body FROM items WHERE sk LIKE 'FILE#%' OR pk LIKE 'BLOB#%'")
    for pk, sk, body in rows:
        if pk.startswith("BLOB#") and BLOB_SHA.fullmatch(pk[len("BLOB#"):]):
            found.add(pk[len("BLOB#"):])
        found.update(re.findall(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", body or ""))
    return found


def task_evidence(task):
    """C5's rows for one task in blob mode: (what, sha256) for every check output, the received envelope, each
    blob recorded at receive (history "blobs") and each blob reference among the envelope's artifacts and
    evidence."""
    rows = []
    for attempt in task.get("attempts") or []:
        for check in attempt.get("checks") or []:
            rows.append(("check " + str(check.get("id")), check.get("sha256")))
    if task.get("envelope_sha256"):
        rows.append(("envelope", task["envelope_sha256"]))
    for entry in task.get("history") or []:
        blobs = entry.get("blobs") if isinstance(entry, dict) else None
        if isinstance(blobs, dict):
            for value, sha in sorted((blobs.get("evidence") or {}).items()):
                rows.append(("receive " + value, sha))
    envelope = task.get("envelope") or {}
    cited = list(envelope.get("artifacts") or []) + [c.get("evidence") for c in envelope.get("criteria") or []
                                                      if isinstance(c, dict)]
    for value in cited:
        sha = parse_blob_ref(value)
        if sha:
            rows.append(("reference " + value, sha))
    return rows


def c5_blobs(task, blobs):
    """C5 in blob mode (D0 section 9): every row of task_evidence resolves to a stored blob with that sha256.
    Returns {"resolved": n, "failures": [{what, sha256, error}]}."""
    resolved, failures = 0, []
    for what, sha in task_evidence(task):
        try:
            blobs.get(sha)
        except Exception as error:   # noqa: BLE001 - every refusal is one C5 failure, named by its class
            failures.append({"what": what, "sha256": sha, "error": type(error).__name__ + ": " + str(error)})
        else:
            resolved += 1
    return {"resolved": resolved, "failures": failures}


class LocalBlobStore:
    """Content-addressed blobs in one local directory (a work-boundary host, and any host whose config selects it)."""

    kind = "local"

    def __init__(self, directory, limit=BLOB_LIMIT):
        directory = Path(directory).expanduser().absolute()
        # Links above the store are resolved once (like an envelope path); inside it every component must be real.
        self.dir = directory.parent.resolve() / directory.name
        self.limit = limit

    def location(self, sha256):
        sha256 = blob_key(sha256)
        return self.dir / "sha256" / sha256[:2] / sha256

    @contextlib.contextmanager
    def _shard(self, sha256, create=False):
        """The descriptor of <dir>/sha256/<aa>, every component a real directory; None when absent."""
        if create:
            plain_directory(self.dir.parent, create=True)
        with directory_fd(self.dir, create=create) as base:
            if base is None:
                yield None
                return
            descriptors = []
            try:
                current = base
                for part in ("sha256", sha256[:2]):
                    if create:
                        try:
                            os.mkdir(part, mode=0o700, dir_fd=current)
                        except FileExistsError:
                            pass
                    try:
                        current = os.open(part, BLOB_DIR_FLAGS, dir_fd=current)
                    except FileNotFoundError:
                        yield None
                        return
                    except OSError:
                        raise BlobError("blob store directory %s is not a real directory" % part) from None
                    descriptors.append(current)
                yield current
            finally:
                for descriptor in reversed(descriptors):
                    os.close(descriptor)

    def get(self, sha256):
        """The verified bytes of one blob; BlobMissing when absent, BlobError when refused."""
        sha256 = blob_key(sha256)
        with self._shard(sha256) as shard:
            if shard is None:
                raise BlobMissing("no blob " + sha256)
            try:
                descriptor = os.open(sha256, BLOB_FILE_FLAGS, dir_fd=shard)
            except FileNotFoundError:
                raise BlobMissing("no blob " + sha256) from None
            except OSError:
                raise BlobError("blob %s is not a regular file" % sha256) from None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise BlobError("blob %s is not a regular file" % sha256)
            blob_within_limit(info.st_size, self.limit)
            data = _read_at_most(descriptor, self.limit + 1)
        finally:
            os.close(descriptor)
        blob_within_limit(len(data), self.limit)
        return blob_verified(data, sha256)

    def exists(self, sha256):
        try:
            self.get(sha256)
        except BlobMissing:
            return False
        return True

    def put(self, data):
        """Store data; returns its sha256. Idempotent: a verified existing copy is kept, a corrupt one replaced."""
        import hashlib
        import secrets
        data = bytes(data)
        blob_within_limit(len(data), self.limit)
        sha256 = hashlib.sha256(data).hexdigest()
        try:
            self.get(sha256)
        except BlobMissing:
            pass
        except BlobError:
            pass   # corrupt or not a regular file: replaced by rename below (rename never follows a link)
        else:
            # A verified copy is kept; its mtime is renewed so the blob sweep (prune.py --blobs) counts a blob
            # that was just cited again as young, even before the citing record is saved.
            with self._shard(sha256) as shard:
                if shard is not None:
                    with contextlib.suppress(OSError):
                        os.utime(sha256, dir_fd=shard, follow_symlinks=False)
            return sha256
        with self._shard(sha256, create=True) as shard:
            temporary = ".tmp-" + secrets.token_hex(8)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=shard)
            try:
                try:
                    view = memoryview(data)
                    while view:
                        view = view[os.write(descriptor, view):]
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                os.replace(temporary, sha256, src_dir_fd=shard, dst_dir_fd=shard)
                os.fsync(shard)   # the rename itself is durable only once its directory is (M10 review N9)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temporary, dir_fd=shard)
                raise
        self.get(sha256)
        return sha256

    def put_file(self, path):
        """Store the regular file at path; returns its sha256."""
        return self.put(read_regular(path, self.limit))

    def remove(self, sha256):
        """Unlink one blob (the name only, never what a link points to); False when it was absent."""
        sha256 = blob_key(sha256)
        with self._shard(sha256) as shard:
            if shard is None:
                return False
            try:
                os.unlink(sha256, dir_fd=shard)
            except FileNotFoundError:
                return False
        return True

    def entries(self):
        """Every entry under <dir>/sha256 as {"name", "sha256" (None for a stray), "size", "mtime", "kind"}.
        Listed by descriptor without following a link (M10 review N5): a linked or non-directory store dir,
        sha256 level or shard is one stray row and is never entered, so nothing outside the store is listed."""
        rows = []

        def stray(name, info):
            rows.append({"name": name, "sha256": None, "size": info.st_size, "mtime": info.st_mtime, "kind": "stray"})

        try:
            with directory_fd(self.dir) as base:
                if base is None:
                    return rows
                try:
                    top = os.open("sha256", BLOB_DIR_FLAGS, dir_fd=base)
                except FileNotFoundError:
                    return rows
                except OSError:
                    stray("sha256", os.stat("sha256", dir_fd=base, follow_symlinks=False))
                    return rows
                try:
                    for shard in sorted(os.listdir(top)):
                        try:
                            where = os.open(shard, BLOB_DIR_FLAGS, dir_fd=top)
                        except OSError:
                            stray(shard, os.stat(shard, dir_fd=top, follow_symlinks=False))
                            continue
                        try:
                            for name in sorted(os.listdir(where)):
                                info = os.stat(name, dir_fd=where, follow_symlinks=False)
                                good = (BLOB_SHA.fullmatch(name) is not None and name[:2] == shard
                                        and stat.S_ISREG(info.st_mode))
                                rows.append({"name": shard + "/" + name, "sha256": name if good else None,
                                             "size": info.st_size, "mtime": info.st_mtime,
                                             "kind": "blob" if good else "stray"})
                        finally:
                            os.close(where)
                finally:
                    os.close(top)
        except ValueError:   # directory_fd: the store dir itself is a link or not a directory
            stray(".", os.lstat(self.dir))
        return rows
