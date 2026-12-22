"""Process identity for the managed worker start proof, on the two reviewed platforms.

Linux: the intent clock is CLOCK_BOOTTIME in clock ticks and a process's start identity is
/proc/<pid>/stat field 22 (starttime) in the same unit. The Linux /proc reads of the proof stay
where they were (placement.py, quota.py); this module holds the Linux clock expression only.

macOS, arm64 only: the intent clock is mach_absolute_time() and a process's start identity is
proc_pid_rusage(RUSAGE_INFO_V6).ri_proc_start_abstime, both in mach ticks. The start identity
stays a decimal string, so `int(start) <= ticks` compares the same way on both platforms.
Every native read sets errno to 0, decides failure from the return value and the exact byte
count, and leaves this module only as ValueError: Gone for ESRCH, Denied for EPERM, plain
ValueError for everything else.

Measured on macOS 27.2.1 arm64 (2026-12-21); the macOS proof is weaker than Linux where noted:
- The start is the fork time. exec keeps it and changes only ri_uuid, so a process forked
  before an intent and exec'ed after it still predates the intent (Linux behaves the same).
- A zombie keeps p_stat 5, e_pgid and e_ppid in the KERN_PROC_ALL snapshot, but getsid() and
  PROC_PIDTBSDINFO give ESRCH. Its session is unknown: a zombie is bound to a worker only by
  its own process group or by its parent's group or session (weaker than Linux).
- Inside the Claude Code sandbox libproc and KERN_PROCARGS2 give EPERM for every process the
  sandbox did not start, while KERN_PROC_ALL and getsid() still answer. The inventory requires
  every same-uid ancestor to be readable, so it fails closed there.
- KERN_PROCARGS2 of a reaped process gives EINVAL (EPERM inside the sandbox), never ESRCH, so
  a failed argv read counts as vanished only after proc_pid_rusage gives ESRCH.
- A deleted executable makes proc_pidpath fail with ENOENT while region 0 keeps the old path.
- Region 0 is the main image: its path equals proc_pidpath and its vnode equals os.stat of
  that path (python, claude, a re-signed sleep). Its LC_UUID equals ri_uuid, except that the
  agy binary has an all-zero LC_UUID, which then binds nothing beyond the path and stat.
- A framework Python runs Resources/Python.app/Contents/MacOS/Python, not sys.executable.
- kern.bootsessionuuid exists; neither platform binds the proof to a boot.
Struct offsets come from the macOS 27.2 SDK headers and are checked at import against the own
process; a mismatch refuses every macOS read.
"""
import ctypes
import errno
import os
from pathlib import Path
import platform
import struct
import sys
import time
from typing import NamedTuple

PROC = Path('/proc')

# <sys/sysctl.h>
CTL_KERN, KERN_PROC, KERN_PROC_ALL, KERN_PROC_PID, KERN_ARGMAX, KERN_PROCARGS2 = 1, 14, 0, 1, 8, 49
# struct kinfo_proc (648 bytes)
KINFO_SIZE = 648
KINFO_START_SEC, KINFO_STAT, KINFO_PID = 0, 36, 40
KINFO_UID, KINFO_PPID, KINFO_PGID = 420, 560, 564
SZOMB = 5
STATES = {1: 'I', 2: 'R', 3: 'S', 4: 'T', SZOMB: 'Z'}
# <sys/proc_info.h>: struct proc_bsdinfo (PROC_PIDTBSDINFO)
PROC_PIDTBSDINFO, BSDINFO_SIZE = 3, 136
BSDINFO_PID, BSDINFO_PPID, BSDINFO_UID, BSDINFO_PGID, BSDINFO_START_SEC = 12, 16, 20, 100, 120
# struct proc_regionwithpathinfo (PROC_PIDREGIONPATHINFO)
PROC_PIDREGIONPATHINFO, REGION_SIZE = 8, 1272
REGION_DEV, REGION_INO, REGION_MTIME, REGION_MTIME_NSEC, REGION_FILE_SIZE, REGION_PATH = 96, 104, 136, 144, 184, 248
PATH_MAX_BYTES = 1024
PIDPATH_SIZE = 4096
# <sys/resource.h>: struct rusage_info_v6 (464 bytes; the v4 fields used sit at the same offsets)
RUSAGE_INFO_V6, RUSAGE_SIZE = 6, 464
RUSAGE_UUID, RUSAGE_START, RUSAGE_EXIT = 0, 80, 88
# <mach-o/loader.h>, <mach-o/fat.h>
CPU_TYPE_ARM64 = 0x0100000C
LC_UUID = 0x1B


class Gone(ValueError):
    """The process does not exist (ESRCH)."""


class Denied(ValueError):
    """The kernel refused to describe this process (EPERM)."""


class Entry(NamedTuple):
    """One KERN_PROC_ALL record: the fields the inventory uses."""
    pid: int
    state: str
    uid: int
    ppid: int
    pgid: int
    start_sec: int


class Usage(NamedTuple):
    uuid: bytes
    start: int
    exit: int


class Bsd(NamedTuple):
    pid: int
    ppid: int
    uid: int
    pgid: int
    start_sec: int


def _boundary(function):
    """Leave this module only through ValueError, whatever ctypes or struct raised."""
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ValueError:
            raise
        except Exception as error:  # noqa: BLE001 - the boundary converts every failure
            raise ValueError('process identity read failed: ' + type(error).__name__ + ': ' + str(error)[:200]) from error
    wrapped.__name__, wrapped.__doc__, wrapped.__wrapped__ = function.__name__, function.__doc__, function
    return wrapped


_NATIVE = None


def _native():
    global _NATIVE
    if _NATIVE is None:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mach_absolute_time.restype = ctypes.c_uint64
        libc.mach_absolute_time.argtypes = []
        libc.proc_pid_rusage.restype = ctypes.c_int
        libc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        libc.proc_pidinfo.restype = ctypes.c_int
        libc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        libc.proc_pidpath.restype = ctypes.c_int
        libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libc.sysctl.restype = ctypes.c_int
        libc.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        _NATIVE = libc
    return _NATIVE


def _call(name, *args):
    """Call one native function with errno cleared first; return (result, errno)."""
    function = getattr(_native(), name)
    ctypes.set_errno(0)
    result = function(*args)
    return result, ctypes.get_errno()


def _failure(what, code):
    if code == errno.ESRCH:
        return Gone(what + ': no such process')
    if code == errno.EPERM:
        return Denied(what + ': not permitted')
    if code == 0:
        return ValueError(what + ' failed without errno')
    return ValueError(what + ' failed: ' + errno.errorcode.get(code, str(code)))


def _check_pid(pid):
    if type(pid) is not int or pid <= 0 or pid > 0x7FFFFFFF:
        raise ValueError('invalid process ID')


def _mach_ticks():
    return int(_call('mach_absolute_time')[0])


def _rusage(pid):
    _check_pid(pid)
    buffer = ctypes.create_string_buffer(RUSAGE_SIZE)
    result, code = _call('proc_pid_rusage', pid, RUSAGE_INFO_V6, buffer)
    if result != 0:
        raise _failure('proc_pid_rusage', code)
    raw = buffer.raw
    start, ended = struct.unpack_from('<QQ', raw, RUSAGE_START)
    if start <= 0:
        raise ValueError('process start abstime is unavailable')
    return Usage(raw[RUSAGE_UUID:RUSAGE_UUID + 16], start, ended)


def _bsdinfo(pid):
    _check_pid(pid)
    buffer = ctypes.create_string_buffer(BSDINFO_SIZE)
    result, code = _call('proc_pidinfo', pid, PROC_PIDTBSDINFO, 0, buffer, BSDINFO_SIZE)
    if result <= 0:
        raise _failure('proc_pidinfo(PROC_PIDTBSDINFO)', code)
    if result != BSDINFO_SIZE:
        raise ValueError('proc_pidinfo(PROC_PIDTBSDINFO) returned %d bytes, not %d' % (result, BSDINFO_SIZE))
    raw = buffer.raw
    info = Bsd(*struct.unpack_from('<iii', raw, BSDINFO_PID), struct.unpack_from('<i', raw, BSDINFO_PGID)[0],
               struct.unpack_from('<Q', raw, BSDINFO_START_SEC)[0])
    if info.pid != pid:
        raise ValueError('proc_pidinfo(PROC_PIDTBSDINFO) described another process')
    return info


def _region0(pid):
    """The vnode of the lowest mapped region, the main image on arm64 (no __PAGEZERO entry)."""
    _check_pid(pid)
    buffer = ctypes.create_string_buffer(REGION_SIZE)
    result, code = _call('proc_pidinfo', pid, PROC_PIDREGIONPATHINFO, 0, buffer, REGION_SIZE)
    if result <= 0:
        raise _failure('proc_pidinfo(PROC_PIDREGIONPATHINFO)', code)
    if result != REGION_SIZE:
        raise ValueError('proc_pidinfo(PROC_PIDREGIONPATHINFO) returned %d bytes, not %d' % (result, REGION_SIZE))
    raw = buffer.raw
    path = raw[REGION_PATH:REGION_PATH + PATH_MAX_BYTES]
    if b'\0' not in path:
        raise ValueError('region path is not terminated')
    seconds, nanoseconds = struct.unpack_from('<qq', raw, REGION_MTIME)
    if not 0 <= nanoseconds < 1_000_000_000:
        raise ValueError('region mtime is malformed')
    return {'device': struct.unpack_from('<i', raw, REGION_DEV)[0], 'inode': struct.unpack_from('<Q', raw, REGION_INO)[0],
            'size': struct.unpack_from('<q', raw, REGION_FILE_SIZE)[0], 'mtime_ns': seconds * 1_000_000_000 + nanoseconds,
            'path': os.fsdecode(path.split(b'\0', 1)[0])}


def _pidpath(pid):
    _check_pid(pid)
    buffer = ctypes.create_string_buffer(PIDPATH_SIZE)
    result, code = _call('proc_pidpath', pid, buffer, PIDPATH_SIZE)
    if result <= 0:
        raise _failure('proc_pidpath', code)
    if result >= PIDPATH_SIZE or b'\0' in buffer.raw[:result]:
        raise ValueError('proc_pidpath returned a malformed path')
    return os.fsdecode(buffer.raw[:result])


def _sysctl(mib, size):
    names = (ctypes.c_int * len(mib))(*mib)
    length = ctypes.c_size_t(size)
    buffer = ctypes.create_string_buffer(size) if size else None
    result, code = _call('sysctl', names, len(mib), buffer, ctypes.byref(length), None, 0)
    return result, code, length.value, (buffer.raw[:length.value] if buffer is not None and result == 0 else b'')


def _entry(raw, offset):
    state = STATES.get(raw[offset + KINFO_STAT])
    if state is None:
        raise ValueError('process inventory has an unknown process state')
    return Entry(struct.unpack_from('<i', raw, offset + KINFO_PID)[0], state,
                 struct.unpack_from('<I', raw, offset + KINFO_UID)[0],
                 struct.unpack_from('<i', raw, offset + KINFO_PPID)[0],
                 struct.unpack_from('<i', raw, offset + KINFO_PGID)[0],
                 struct.unpack_from('<q', raw, offset + KINFO_START_SEC)[0])


def _kinfo(pid):
    _check_pid(pid)
    result, code, length, raw = _sysctl([CTL_KERN, KERN_PROC, KERN_PROC_PID, pid], KINFO_SIZE)
    if result != 0:
        raise _failure('sysctl(KERN_PROC_PID)', code)
    if length == 0:
        raise Gone('sysctl(KERN_PROC_PID): no such process')
    if length != KINFO_SIZE:
        raise ValueError('sysctl(KERN_PROC_PID) returned %d bytes, not %d' % (length, KINFO_SIZE))
    entry = _entry(raw, 0)
    if entry.pid != pid:
        raise ValueError('sysctl(KERN_PROC_PID) described another process')
    return entry


def _snapshot():
    """Every process from one KERN_PROC_ALL read; a partial (ENOMEM) read is retried, never used."""
    for _ in range(8):
        result, code, length, _raw = _sysctl([CTL_KERN, KERN_PROC, KERN_PROC_ALL], 0)
        if result != 0:
            raise _failure('sysctl(KERN_PROC_ALL) size', code)
        result, code, length, raw = _sysctl([CTL_KERN, KERN_PROC, KERN_PROC_ALL], length + 64 * KINFO_SIZE)
        if result == 0:
            break
        if code != errno.ENOMEM:
            raise _failure('sysctl(KERN_PROC_ALL)', code)
    else:
        raise ValueError('sysctl(KERN_PROC_ALL) kept growing; no complete snapshot')
    if length == 0 or length % KINFO_SIZE:
        raise ValueError('sysctl(KERN_PROC_ALL) returned %d bytes, not a multiple of %d' % (length, KINFO_SIZE))
    snapshot = {}
    for offset in range(0, length, KINFO_SIZE):
        entry = _entry(raw, offset)
        if entry.pid < 0 or entry.pid in snapshot:
            raise ValueError('process inventory is malformed')
        snapshot[entry.pid] = entry
    return snapshot


def _argmax():
    result, code, length, raw = _sysctl([CTL_KERN, KERN_ARGMAX], 4)
    if result != 0 or length != 4:
        raise _failure('sysctl(KERN_ARGMAX)', code)
    value = struct.unpack('<i', raw)[0]
    if not 4096 <= value <= 64 * 1024 * 1024:
        raise ValueError('sysctl(KERN_ARGMAX) is out of range')
    return value


def _procargs(pid):
    """argv as NUL-terminated strings, the shape of Linux /proc/<pid>/cmdline."""
    _check_pid(pid)
    result, code, length, raw = _sysctl([CTL_KERN, KERN_PROCARGS2, pid], _argmax())
    if result != 0:
        raise _failure('sysctl(KERN_PROCARGS2)', code)
    if length < 4:
        raise ValueError('sysctl(KERN_PROCARGS2) is truncated')
    argc = struct.unpack_from('<i', raw, 0)[0]
    position = raw.find(b'\0', 4)
    if argc < 0 or position < 0:
        raise ValueError('sysctl(KERN_PROCARGS2) is malformed')
    while position < length and raw[position] == 0:
        position += 1
    arguments = []
    for _ in range(argc):
        end = raw.find(b'\0', position)
        if end < 0:
            raise ValueError('sysctl(KERN_PROCARGS2) has fewer arguments than argc')
        arguments.append(raw[position:end] + b'\0')
        position = end + 1
    return b''.join(arguments)


def _getsid(pid):
    _check_pid(pid)
    try:
        return os.getsid(pid)
    except OSError as error:
        raise _failure('getsid', error.errno) from error


def _self_test():
    """Positive controls on the own process; any mismatch means the struct offsets drifted."""
    me = os.getpid()
    entry, info, usage = _kinfo(me), _bsdinfo(me), _rusage(me)
    now = _mach_ticks()
    path, region = _pidpath(me), _region0(me)
    image = os.stat(path)
    snapshot = _snapshot()
    checks = {
        'pid': entry.pid == info.pid == me,
        'process group': entry.pgid == info.pgid == os.getpgid(0),
        'parent': entry.ppid == info.ppid == os.getppid(),
        'uid': entry.uid == info.uid == os.geteuid(),
        'state': entry.state == 'R' or entry.state == 'S',
        'start seconds': entry.start_sec == info.start_sec > 0,
        'start abstime': 0 < usage.start <= now and usage.exit == 0,
        'session': _getsid(me) == os.getsid(0),
        'region path': region['path'] == path,
        'region vnode': (region['device'], region['inode'], region['size'], region['mtime_ns'])
                        == (image.st_dev, image.st_ino, image.st_size, image.st_mtime_ns),
        'snapshot': snapshot.get(me) == entry,
    }
    with open(path, 'rb') as handle:
        uuids = image_uuids(handle.fileno())
    checks['image uuid'] = not uuids or usage.uuid in uuids
    failed = sorted(name for name, passed in checks.items() if not passed)
    if failed:
        raise ValueError('macOS process identity self-test failed: ' + ', '.join(failed))


_SELF_TEST_ERROR = None


def system():
    """'linux' or 'darwin' when this host has a reviewed process identity; ValueError otherwise."""
    if sys.platform == 'linux':
        return 'linux'
    if sys.platform == 'darwin':
        if platform.machine() != 'arm64':
            raise ValueError('macOS process identity is reviewed on arm64 only (Intel and Rosetta are refused)')
        if _SELF_TEST_ERROR is not None:
            raise ValueError(_SELF_TEST_ERROR)
        return 'darwin'
    raise ValueError('platform has no reviewed process identity')


def darwin():
    """True on reviewed macOS, False on Linux; refuses every other platform."""
    return system() == 'darwin'


def require_linux(what):
    """Refuse `what` on every platform but Linux (owner decision: hc only on macOS)."""
    if system() != 'linux':
        raise ValueError(what + ' is refused on macOS until it is live-verified')


@_boundary
def boot_clock():
    """The intent clock, in the unit of start identities on this platform."""
    if system() == 'darwin':
        return _mach_ticks()
    return int(time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf('SC_CLK_TCK'))


@_boundary
def start_identity(pid):
    """The start identity of pid as the ledger records it (a decimal string)."""
    if system() == 'darwin':
        return str(_rusage(pid).start)
    return (PROC / str(pid) / 'stat').read_text().rsplit(') ', 1)[1].split()[19]


@_boundary
def image_uuids(fd):
    """LC_UUID of every arm64 slice of the Mach-O file open on fd; empty when there is none."""
    def read(offset, size):
        data = os.pread(fd, size, offset)
        if len(data) != size:
            raise ValueError('Mach-O file is truncated')
        return data

    def thin(offset):
        magic, cpu, _sub, _type, count, commands = struct.unpack('<IiiIII', read(offset, 24))
        if magic != 0xFEEDFACF or cpu != CPU_TYPE_ARM64 or count > 4096 or commands > 16 * 1024 * 1024:
            return None
        table, position = read(offset + 32, commands), 0
        for _ in range(count):
            command, size = struct.unpack_from('<II', table, position)
            if size < 8 or position + size > commands:
                raise ValueError('Mach-O load commands are malformed')
            if command == LC_UUID:
                if size < 24:
                    raise ValueError('Mach-O LC_UUID is malformed')
                return table[position + 8:position + 24]
            position += size
        return None

    head = read(0, 8)
    magic = struct.unpack('>I', head[:4])[0]
    if magic in (0xCAFEBABE, 0xCAFEBABF):
        count = struct.unpack('>I', head[4:])[0]
        if count > 64:
            raise ValueError('Mach-O fat header is malformed')
        width = 32 if magic == 0xCAFEBABF else 20
        found = set()
        for index in range(count):
            record = read(8 + index * width, width)
            cpu = struct.unpack('>i', record[:4])[0]
            offset = struct.unpack('>Q', record[8:16])[0] if width == 32 else struct.unpack('>I', record[8:12])[0]
            uuid = thin(offset) if cpu == CPU_TYPE_ARM64 else None
            if uuid is not None:
                found.add(uuid)
        return found
    if struct.unpack('<I', head[:4])[0] == 0xFEEDFACF:
        uuid = thin(0)
        return {uuid} if uuid is not None else set()
    return set()


@_boundary
def running_image(pid):
    """The image pid runs, read between two start reads: start, path, region-0 vnode, ri_uuid."""
    if system() != 'darwin':
        raise ValueError('running_image is the macOS reader')
    first = _rusage(pid)
    if first.exit:
        raise ValueError('process has exited')
    try:
        path = _pidpath(pid)
    except Gone:
        raise
    except ValueError as error:
        raise ValueError('process executable path is unavailable (deleted or replaced binary)') from error
    region = _region0(pid)
    second = _rusage(pid)
    if second != first:
        raise ValueError('process identity changed while reading its image')
    if region['path'] != path:
        raise ValueError('region 0 is not the executable proc_pidpath names')
    return {**region, 'start': str(first.start), 'uuid': first.uuid}


@_boundary
def process_group_identity(pid, start):
    """(process group, session) of the live process pid with this start identity."""
    if system() != 'darwin':
        raise ValueError('process_group_identity is the macOS reader')
    try:
        first = _bsdinfo(pid)
        session = _getsid(pid)
        second = _bsdinfo(pid)
        entry = _kinfo(pid)
        usage = _rusage(pid)
    except ValueError as error:
        raise ValueError('native process group identity is unavailable') from error
    if (first.pgid != second.pgid or entry.pgid != first.pgid or entry.state == 'Z' or usage.exit
            or str(usage.start) != str(start) or first.pgid <= 0 or session <= 0):
        raise ValueError('native process group or start identity changed')
    return first.pgid, session


@_boundary
def is_live(pid, start):
    """Whether pid is still the unexited process with this start identity."""
    if system() != 'darwin':
        raise ValueError('is_live is the macOS reader')
    try:
        usage = _rusage(pid)
    except Gone:
        return False
    return str(usage.start) == str(start) and not usage.exit


def _ancestor_control(snapshot):
    """Every same-uid ancestor must be in the snapshot and fully readable; at least one must exist."""
    me, euid = os.getpid(), os.geteuid()
    pid, seen, readable = snapshot[me].ppid, {me}, 0
    while pid > 1:
        entry = snapshot.get(pid)
        if entry is None or pid in seen:
            raise ValueError('process inventory failed its positive control: the ancestor chain is broken')
        seen.add(pid)
        if entry.uid == euid:
            try:
                _rusage(pid), _bsdinfo(pid), _procargs(pid)
            except ValueError as error:
                raise ValueError('process inventory incomplete: same-uid ancestor %d is unreadable '
                                 '(inside the Claude Code sandbox?)' % pid) from error
            readable += 1
        pid = entry.ppid
    if not readable:
        raise ValueError('process inventory failed its positive control: no same-uid ancestor')


def inventory():
    """One KERN_PROC_ALL snapshot, accepted only after its positive controls pass."""
    snapshot = _snapshot()
    me = os.getpid()
    own = snapshot.get(me)
    if own is None or own.pgid != os.getpgid(0) or own.ppid != os.getppid() or own.uid != os.geteuid():
        raise ValueError('process inventory failed its positive control')
    _ancestor_control(snapshot)
    return snapshot


def _exited_after_snapshot(pid, entry):
    """After a failed read: True when pid has since exited, None when it is gone; refuses otherwise."""
    try:
        usage = _rusage(pid)
    except Gone:
        return None
    except Denied:
        if entry.uid == os.geteuid():
            raise ValueError('process inventory incomplete')
        return False
    return bool(usage.exit)


@_boundary
def group_is_empty(group, session, allowed_pids=()):
    """macOS process_group_is_empty: no process outside allowed_pids is in the group or session."""
    if system() != 'darwin':
        raise ValueError('group_is_empty is the macOS reader')
    snapshot = inventory()
    sessions = {}

    def session_of(pid):
        """Session id; None when unknown (a zombie, or exiting); False when the process is gone."""
        if pid not in sessions:
            try:
                sessions[pid] = _getsid(pid)
            except Gone:
                entry = snapshot.get(pid)
                if entry is None:
                    sessions[pid] = False
                elif entry.state == 'Z':
                    sessions[pid] = None
                else:
                    exited = _exited_after_snapshot(pid, entry)
                    sessions[pid] = False if exited is None else None
            except Denied:
                if snapshot[pid].uid == os.geteuid():
                    raise ValueError('process inventory incomplete')
                sessions[pid] = None
        return sessions[pid]

    def present(pid, entry):
        """A group member from the snapshot still counts unless it has been reaped since."""
        try:
            _rusage(pid)
        except Gone:
            return False
        except Denied:
            if entry.uid == os.geteuid():
                raise
        return True

    occupied = []
    for pid, entry in snapshot.items():
        if pid == 0 or pid in allowed_pids:
            continue
        try:
            if entry.pgid == group:
                if present(pid, entry):
                    occupied.append(pid)
                continue
            current = session_of(pid)
            if current == session and current is not False:
                occupied.append(pid)
            elif current is None:
                # Session unknown: bound to the worker only through its parent's group or session.
                parent = snapshot.get(entry.ppid)
                if parent is not None and entry.ppid > 1 and (parent.pgid == group or session_of(entry.ppid) == session):
                    occupied.append(pid)
        except ValueError as error:
            raise ValueError('native process group inventory is incomplete: ' + str(error)) from error
    return not occupied


@_boundary
def attribution_inventory(worker_pid):
    """macOS processes and counts for attributed_process_scan, from one KERN_PROC_ALL snapshot.

    A same-uid process whose argv cannot be read raises instead of counting as unreadable;
    another user's process is counted unreadable and still joins the parent chain.
    """
    if system() != 'darwin':
        raise ValueError('attribution_inventory is the macOS reader')
    snapshot = inventory()
    euid = os.geteuid()
    counts = {'seen': 0, 'stat_readable': 0, 'cmdline_readable': 0, 'unreadable': 0, 'vanished': 0}
    processes = {}
    for pid, entry in snapshot.items():
        if pid == 0:
            continue
        counts['seen'] += 1
        counts['stat_readable'] += 1
        state, command = entry.state, b''
        if state == 'Z':
            counts['cmdline_readable'] += 1
        else:
            try:
                command = _procargs(pid)
                counts['cmdline_readable'] += 1
            except Gone:
                counts['vanished'] += 1
                continue
            except ValueError as error:
                exited = _exited_after_snapshot(pid, entry)
                if exited is None:
                    counts['vanished'] += 1
                    continue
                if exited:
                    state = 'Z'
                    counts['cmdline_readable'] += 1
                elif entry.uid == euid:
                    raise ValueError('process inventory incomplete') from error
                else:
                    counts['unreadable'] += 1
        start = None
        if pid == worker_pid:
            try:
                start = str(_rusage(pid).start)
            except Gone:
                counts['vanished'] += 1
                continue
            except Denied:
                if entry.uid == euid:
                    raise ValueError('process inventory incomplete')
        processes[pid] = {'parent': entry.ppid, 'start': start, 'state': state, 'cmdline': command}
    return processes, counts


def run_self_test():
    """Run the macOS positive controls again; system() refuses while they fail."""
    global _SELF_TEST_ERROR
    _SELF_TEST_ERROR = None
    if sys.platform == 'darwin' and platform.machine() == 'arm64':
        try:
            _boundary(_self_test)()
        except ValueError as error:
            _SELF_TEST_ERROR = str(error)
    return _SELF_TEST_ERROR


run_self_test()
