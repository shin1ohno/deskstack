"""Process identity: the Linux expressions verbatim, the macOS reads against real processes.

The macOS classes run only on arm64 macOS and use real child processes; nothing in them mocks
the clock or the start read. Tests that take a process inventory need every same-uid ancestor
to be readable, so inside the Claude Code sandbox they fail closed with
'process inventory incomplete' (that refusal is the positive control, not a test bug).
"""
import ctypes
import errno
import inspect
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import procid
from test_quota import owned_native_copy

DARWIN = sys.platform == 'darwin' and platform.machine() == 'arm64'
darwin_only = unittest.skipUnless(DARWIN, 'macOS arm64 process reads')


def wait_for(predicate, what, timeout=10.0):
    """Poll predicate; a ValueError (a read during exec) counts as not yet."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return
        except ValueError:
            pass
        if time.monotonic() > deadline:
            raise AssertionError('timed out waiting for ' + what)
        time.sleep(.01)


def image_is(pid, path):
    return procid.running_image(pid)['path'] == path


class Fake:
    """A native library whose every function returns `result` and leaves errno alone."""
    def __init__(self, result):
        self.result = result

    def __getattr__(self, name):
        return lambda *args: self.result


class LinuxExpressionTest(unittest.TestCase):
    """procid's Linux branch is the expression the start proof used before it existed."""

    def test_boot_clock_is_the_boottime_tick_expression(self):
        source = inspect.getsource(procid.boot_clock.__wrapped__)
        self.assertIn("return int(time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf('SC_CLK_TCK'))", source)
        with patch.object(procid, 'system', return_value='linux'), \
                patch.object(time, 'CLOCK_BOOTTIME', 7, create=True), \
                patch.object(time, 'clock_gettime', side_effect=lambda clock: {7: 12345.678}[clock]), \
                patch.object(os, 'sysconf', side_effect=lambda name: {'SC_CLK_TCK': 100}[name]):
            self.assertEqual(procid.boot_clock(), 1234567)

    def test_start_identity_is_field_22_of_proc_stat(self):
        source = inspect.getsource(procid.start_identity.__wrapped__)
        self.assertIn("return (PROC / str(pid) / 'stat').read_text().rsplit(') ', 1)[1].split()[19]", source)
        with tempfile.TemporaryDirectory() as temporary:
            (Path(temporary) / '123').mkdir()
            # comm may itself contain ') '; the last one ends it. Field 3 is the state.
            fields = ['S'] + [str(number) for number in range(4, 53)]
            (Path(temporary) / '123' / 'stat').write_text('123 (a) b) c) ' + ' '.join(fields) + '\n')
            with patch.object(procid, 'system', return_value='linux'), patch.object(procid, 'PROC', Path(temporary)):
                self.assertEqual(procid.start_identity(123), '22')
                with self.assertRaises(ValueError):
                    procid.start_identity(124)

    @unittest.skipUnless(sys.platform == 'linux', 'Linux /proc')
    def test_linux_start_identity_matches_the_kernel(self):
        child = subprocess.Popen(['sleep', '30'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        expected = Path('/proc/%d/stat' % child.pid).read_text().rsplit(') ', 1)[1].split()[19]
        self.assertEqual(procid.start_identity(child.pid), expected)
        self.assertFalse(procid.darwin())


class PlatformTest(unittest.TestCase):
    def test_unreviewed_platforms_are_refused(self):
        with patch.object(sys, 'platform', 'freebsd14'):
            with self.assertRaisesRegex(ValueError, 'no reviewed process identity'):
                procid.system()
            with self.assertRaisesRegex(ValueError, 'no reviewed process identity'):
                procid.boot_clock()

    def test_intel_and_rosetta_macos_are_refused(self):
        # Under Rosetta platform.machine() reports x86_64, as on an Intel Mac.
        with patch.object(sys, 'platform', 'darwin'), patch.object(platform, 'machine', return_value='x86_64'):
            with self.assertRaisesRegex(ValueError, 'arm64 only'):
                procid.system()
            with self.assertRaisesRegex(ValueError, 'arm64 only'):
                procid.require_linux('a herdr1 managed worker')

    def test_require_linux_names_the_refused_route(self):
        with patch.object(procid, 'system', return_value='darwin'):
            with self.assertRaisesRegex(ValueError, '^a herdr1 managed worker is refused on macOS until it is live-verified$'):
                procid.require_linux('a herdr1 managed worker')
        with patch.object(procid, 'system', return_value='linux'):
            self.assertIsNone(procid.require_linux('a herdr1 managed worker'))

    def test_failed_self_test_refuses_every_macos_read(self):
        with patch.object(sys, 'platform', 'darwin'), patch.object(platform, 'machine', return_value='arm64'), \
                patch.object(procid, '_SELF_TEST_ERROR', 'macOS process identity self-test failed: process group'):
            with self.assertRaisesRegex(ValueError, 'self-test failed'):
                procid.start_identity(os.getpid())


class BoundaryTest(unittest.TestCase):
    """Every failure leaves procid as ValueError, so callers that catch ValueError release state."""

    def test_any_failure_becomes_value_error(self):
        for error in (struct.error('unpack requires a buffer of 648 bytes'), ctypes.ArgumentError('argument 3'),
                      OverflowError('int too big'), AttributeError('dlsym(RTLD_DEFAULT, proc_pid_rusage)'),
                      TypeError('bad'), IndexError('range'), OSError(errno.EIO, 'io'), KeyError('k')):
            with self.subTest(error=type(error).__name__):
                def broken():
                    raise error
                with self.assertRaises(ValueError) as caught:
                    procid._boundary(broken)()
                self.assertIs(caught.exception.__cause__, error)

    def test_value_errors_pass_through_with_their_class(self):
        def gone():
            raise procid.Gone('proc_pid_rusage: no such process')
        with self.assertRaises(procid.Gone):
            procid._boundary(gone)()

    def test_missing_native_symbol_is_a_value_error_on_the_public_readers(self):
        with patch.object(procid, 'system', return_value='darwin'), \
                patch.object(procid, '_call', side_effect=AttributeError('dlsym(RTLD_DEFAULT, proc_pid_rusage)')):
            for reader in (lambda: procid.start_identity(os.getpid()), procid.boot_clock,
                           lambda: procid.running_image(os.getpid()),
                           lambda: procid.is_live(os.getpid(), '1'),
                           lambda: procid.process_group_identity(os.getpid(), '1'),
                           lambda: procid.group_is_empty(1, 1),
                           lambda: procid.attribution_inventory(os.getpid())):
                with self.assertRaises(ValueError):
                    reader()

    def test_struct_error_from_a_short_buffer_is_a_value_error(self):
        with patch.object(procid, 'system', return_value='darwin'), \
                patch.object(procid, '_rusage', side_effect=struct.error('unpack_from requires a buffer of at least 96 bytes')):
            with self.assertRaises(ValueError):
                procid.start_identity(os.getpid())


class ErrnoTest(unittest.TestCase):
    """errno is cleared before every native call; a stale value never decides the outcome."""

    def test_stale_esrch_is_not_read_as_gone(self):
        with patch.object(procid, '_native', return_value=Fake(-1)):
            ctypes.set_errno(errno.ESRCH)
            with self.assertRaises(ValueError) as caught:
                procid._rusage(os.getpid())
            self.assertNotIsInstance(caught.exception, procid.Gone)
            self.assertIn('without errno', str(caught.exception))
            with patch.object(procid, 'system', return_value='darwin'):
                ctypes.set_errno(errno.ESRCH)
                with self.assertRaisesRegex(ValueError, 'without errno'):
                    procid.is_live(os.getpid(), '1')

    def test_zero_return_without_errno_is_a_failure(self):
        with patch.object(procid, '_native', return_value=Fake(0)):
            ctypes.set_errno(errno.ESRCH)
            with self.assertRaisesRegex(ValueError, 'PROC_PIDTBSDINFO.*without errno'):
                procid._bsdinfo(os.getpid())
            with self.assertRaisesRegex(ValueError, 'proc_pidpath failed without errno'):
                procid._pidpath(os.getpid())

    def test_short_struct_reads_are_refused(self):
        with patch.object(procid, '_native', return_value=Fake(procid.BSDINFO_SIZE - 8)):
            with self.assertRaisesRegex(ValueError, 'returned 128 bytes, not 136'):
                procid._bsdinfo(os.getpid())
        with patch.object(procid, '_native', return_value=Fake(procid.REGION_SIZE - 8)):
            with self.assertRaisesRegex(ValueError, 'returned 1264 bytes, not 1272'):
                procid._region0(os.getpid())

    def test_invalid_process_ids_are_refused_before_any_call(self):
        for pid in (0, -1, True, '12', 2 ** 31):
            with self.subTest(pid=pid), self.assertRaisesRegex(ValueError, 'invalid process ID'):
                procid._rusage(pid)

    @darwin_only
    def test_real_eperm_under_a_stale_esrch_is_denied(self):
        # launchd is root's: a same-user read is refused (EPERM), in and out of the sandbox.
        ctypes.set_errno(errno.ESRCH)
        with self.assertRaises(procid.Denied):
            procid._rusage(1)
        ctypes.set_errno(errno.ESRCH)
        with self.assertRaises(procid.Denied):
            procid.is_live(1, '1')


@darwin_only
class DarwinSelfTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(procid.run_self_test)

    def test_self_test_passes_on_the_reviewed_layout(self):
        self.assertIsNone(procid.run_self_test())
        self.assertEqual(procid.system(), 'darwin')

    def test_drifted_offsets_refuse_every_read(self):
        for name, value in (('KINFO_PGID', procid.KINFO_PGID + 4), ('KINFO_PPID', procid.KINFO_PPID + 8),
                            ('KINFO_STAT', procid.KINFO_STAT + 1), ('KINFO_UID', procid.KINFO_UID + 4),
                            ('BSDINFO_SIZE', procid.BSDINFO_SIZE - 8), ('BSDINFO_PGID', procid.BSDINFO_PGID + 4),
                            ('RUSAGE_START', procid.RUSAGE_EXIT), ('REGION_INO', procid.REGION_INO + 8),
                            ('REGION_PATH', procid.REGION_PATH + 8), ('RUSAGE_UUID', procid.RUSAGE_UUID + 8),
                            ('KINFO_SIZE', procid.KINFO_SIZE + 8)):
            with self.subTest(name=name), patch.object(procid, name, value):
                self.assertIsNotNone(procid.run_self_test())
                with self.assertRaises(ValueError):
                    procid.system()
                with self.assertRaises(ValueError):
                    procid.boot_clock()
        self.assertIsNone(procid.run_self_test())


@darwin_only
class DarwinClockTest(unittest.TestCase):
    """The intent clock and the start identity share one unit (mach ticks)."""

    def spawn(self):
        child = subprocess.Popen(['/bin/sleep', '30'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def test_process_started_after_intent_is_ok(self):
        intent = procid.boot_clock()
        child = self.spawn()
        start = procid.start_identity(child.pid)
        self.assertGreater(int(start), intent)
        self.assertLessEqual(int(start), procid.boot_clock())

    def test_process_started_before_intent_is_preexisting(self):
        child = self.spawn()
        time.sleep(.01)
        intent = procid.boot_clock()
        # The start proof refuses exactly this: int(start_identity) <= intent ticks.
        self.assertLessEqual(int(procid.start_identity(child.pid)), intent)

    def test_exec_after_intent_keeps_the_fork_time_and_is_refused(self):
        child = subprocess.Popen([sys.executable, '-c', "import os, sys; print('ready', flush=True); "
                                  "sys.stdin.read(1); os.execv('/bin/sleep', ['sleep', '30'])"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertEqual(child.stdout.readline(), b'ready\n')
        before = procid.running_image(child.pid)
        self.assertNotEqual(before['path'], '/bin/sleep')
        intent = procid.boot_clock()
        child.stdin.write(b'x')
        child.stdin.close()
        wait_for(lambda: image_is(child.pid, '/bin/sleep'), 'the exec')
        after = procid.running_image(child.pid)
        self.assertEqual(after['start'], before['start'])
        self.assertNotEqual(after['uuid'], before['uuid'])
        self.assertLessEqual(int(after['start']), intent)


@darwin_only
class DarwinImageTest(unittest.TestCase):
    def native(self):
        directory = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, directory, True)
        executable = directory / 'native-sleep'
        owned_native_copy(executable)
        return executable

    def spawn(self, argv, image=None, **options):
        child = subprocess.Popen([str(part) for part in argv], **options)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        wait_for(lambda: image_is(child.pid, image or str(argv[0])), 'the image')
        return child

    def test_running_image_binds_path_vnode_and_mach_o_uuid(self):
        executable = self.native()
        child = self.spawn([executable, '30'])
        image = procid.running_image(child.pid)
        info = os.stat(executable)
        self.assertEqual(image['path'], str(executable))
        self.assertEqual((image['device'], image['inode'], image['size'], image['mtime_ns']),
                         (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        self.assertEqual(image['start'], procid.start_identity(child.pid))
        with open(executable, 'rb') as handle:
            self.assertIn(image['uuid'], procid.image_uuids(handle.fileno()))
        with open(os.path.realpath(sys.executable), 'rb') as handle:
            self.assertNotIn(image['uuid'], procid.image_uuids(handle.fileno()))

    def test_native_process_proof_binds_region_vnode_and_image_uuid(self):
        import quota
        executable = self.native()
        child = self.spawn([executable, '30'])
        expected = quota.executable_stat(str(executable))
        proof = quota.verify_native_process(child.pid, str(executable), expected)
        self.assertEqual(proof, {'pid': child.pid, 'start_identity': procid.start_identity(child.pid),
                                 'executable_stat': expected})
        with patch.object(procid, 'image_uuids', return_value={b'X' * 16}):
            with self.assertRaisesRegex(ValueError, 'image UUID differs'):
                quota.verify_native_process(child.pid, str(executable), expected)
        # An all-zero LC_UUID (the agy binary) binds nothing beyond path, vnode and stat.
        with patch.object(procid, 'image_uuids', return_value={bytes(16)}):
            self.assertEqual(quota.verify_native_process(child.pid, str(executable), expected), proof)
        real = procid._region0
        with patch.object(procid, '_region0', lambda pid: {**real(pid), 'path': '/usr/bin/true'}):
            with self.assertRaisesRegex(ValueError, 'region 0 is not'):
                quota.verify_native_process(child.pid, str(executable), expected)
        with self.assertRaisesRegex(ValueError, 'stat changed'):
            quota.verify_native_process(child.pid, str(executable), {**expected, 'size': expected['size'] + 1})
        replacement = executable.with_name('replacement')
        owned_native_copy(replacement)
        os.replace(replacement, executable)
        with self.assertRaisesRegex(ValueError, 'inode changed'):
            quota.verify_native_process(child.pid, str(executable), quota.executable_stat(str(executable)))
        with self.assertRaisesRegex(ValueError, 'refused on macOS'):
            quota.verify_codex_rpc_process(child.pid, str(executable), expected)

    def test_deleted_binary_is_refused(self):
        executable = self.native()
        child = self.spawn([executable, '30'])
        executable.unlink()
        with self.assertRaisesRegex(ValueError, 'deleted or replaced binary'):
            procid.running_image(child.pid)

    def test_replaced_binary_keeps_the_old_vnode(self):
        executable = self.native()
        child = self.spawn([executable, '30'])
        replacement = executable.with_name('replacement')
        owned_native_copy(replacement)
        os.replace(replacement, executable)
        image = procid.running_image(child.pid)
        self.assertEqual(image['path'], str(executable))
        self.assertNotEqual(image['inode'], os.stat(executable).st_ino)

    def test_interpreter_run_script_is_not_its_own_image(self):
        directory = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, directory, True)
        script = directory / 'native.sh'
        script.write_text('#!/bin/sh\nread line\n')
        script.chmod(0o700)
        child = self.spawn([script], image='/bin/sh', stdin=subprocess.PIPE)
        self.addCleanup(child.stdin.close)
        self.assertNotEqual(procid.running_image(child.pid)['path'], str(script))

    def test_image_uuids_reads_only_arm64_slices(self):
        def thin(cpu, uuid):
            command = struct.pack('<II', procid.LC_UUID, 24) + uuid
            return struct.pack('<IiiIIII', 0xFEEDFACF, cpu, 0, 2, 1, len(command), 0) + b'\0' * 4 + command
        arm, intel = thin(procid.CPU_TYPE_ARM64, b'A' * 16), thin(0x01000007, b'I' * 16)
        fat = struct.pack('>II', 0xCAFEBABE, 2)
        fat += struct.pack('>iiIII', 0x01000007, 3, 4096, len(intel), 12)
        fat += struct.pack('>iiIII', procid.CPU_TYPE_ARM64, 2, 8192, len(arm), 14)
        blob = fat.ljust(4096, b'\0') + intel.ljust(4096, b'\0') + arm
        with tempfile.TemporaryFile() as handle:
            handle.write(blob)
            handle.flush()
            self.assertEqual(procid.image_uuids(handle.fileno()), {b'A' * 16})
        with tempfile.TemporaryFile() as handle:
            handle.write(b'#!/bin/sh\n')
            handle.flush()
            self.assertEqual(procid.image_uuids(handle.fileno()), set())
        with tempfile.TemporaryFile() as handle:
            handle.write(arm[:40])
            handle.flush()
            with self.assertRaises(ValueError):
                procid.image_uuids(handle.fileno())


@darwin_only
class DarwinRaceTest(unittest.TestCase):
    """running_image brackets its reads with two start reads; an exit between them refuses."""

    def spawn(self):
        child = subprocess.Popen(['/bin/sleep', '30'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        wait_for(lambda: image_is(child.pid, '/bin/sleep'), 'the image')
        return child

    def test_reap_between_the_two_start_reads_is_refused(self):
        child = self.spawn()
        real = procid._region0

        def read_then_reap(pid):
            value = real(pid)
            child.kill()
            child.wait()
            return value
        with patch.object(procid, '_region0', read_then_reap):
            with self.assertRaises(procid.Gone):
                procid.running_image(child.pid)

    def test_exit_between_the_two_start_reads_is_refused(self):
        child = self.spawn()
        real = procid._region0

        def read_then_kill(pid):
            value = real(pid)
            child.kill()
            # Left unreaped: a zombie still answers proc_pid_rusage, now with an exit time.
            wait_for(lambda: procid._kinfo(child.pid).state == 'Z', 'the zombie')
            return value
        with patch.object(procid, '_region0', read_then_kill):
            with self.assertRaisesRegex(ValueError, 'changed while reading'):
                procid.running_image(child.pid)
        self.assertFalse(procid.is_live(child.pid, procid.start_identity(child.pid)))

    def test_process_group_identity_requires_a_stable_group(self):
        child = self.spawn()
        start = procid.start_identity(child.pid)
        self.assertEqual(procid.process_group_identity(child.pid, start), (os.getpgid(child.pid), os.getsid(child.pid)))
        real = procid._bsdinfo
        reads = []

        def moved(pid):
            info = real(pid)
            reads.append(pid)
            return info._replace(pgid=info.pgid + 1) if len(reads) == 2 else info
        with patch.object(procid, '_bsdinfo', moved):
            with self.assertRaisesRegex(ValueError, 'changed'):
                procid.process_group_identity(child.pid, start)
        with self.assertRaisesRegex(ValueError, 'changed'):
            procid.process_group_identity(child.pid, str(int(start) + 1))


@darwin_only
class DarwinInventoryTest(unittest.TestCase):
    """One KERN_PROC_ALL snapshot; a same-uid process that cannot be read refuses the scan."""

    def spawn(self, argv=('/bin/sleep', '30'), **options):
        child = subprocess.Popen(list(argv), **options)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    @staticmethod
    def kill_quietly(pid):
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass

    def test_inventory_sees_own_process_children_and_other_users(self):
        child = self.spawn()
        wait_for(lambda: image_is(child.pid, '/bin/sleep'), 'the exec')
        processes, counts = procid.attribution_inventory(child.pid)
        self.assertIn(os.getpid(), processes)
        self.assertEqual(processes[child.pid]['cmdline'], b'/bin/sleep\x0030\x00')
        self.assertEqual(processes[child.pid]['parent'], os.getpid())
        self.assertEqual(processes[child.pid]['start'], procid.start_identity(child.pid))
        self.assertIsNone(processes[os.getpid()]['start'])
        # launchd (root) cannot be read by this user: it is counted, not trusted, and not fatal.
        self.assertIn(1, processes)
        self.assertGreater(counts['unreadable'], 0)
        self.assertEqual(counts['seen'], counts['stat_readable'])

    def test_process_reaped_after_the_snapshot_counts_as_vanished(self):
        child = self.spawn()
        wait_for(lambda: image_is(child.pid, '/bin/sleep'), 'the exec')
        real = procid._procargs

        def reaped_first(pid):
            if pid == child.pid:
                child.kill()
                child.wait()
            return real(pid)
        _, before = procid.attribution_inventory(os.getpid())
        with patch.object(procid, '_procargs', reaped_first):
            processes, counts = procid.attribution_inventory(os.getpid())
        self.assertNotIn(child.pid, processes)
        self.assertGreaterEqual(counts['vanished'], 1)
        self.assertEqual(counts['seen'], counts['stat_readable'])
        self.assertGreater(before['cmdline_readable'], 0)

    def test_unreadable_same_uid_process_refuses_the_scan(self):
        child = self.spawn()
        real = procid._procargs

        def denied(pid):
            if pid == child.pid:
                raise procid.Denied('sysctl(KERN_PROCARGS2): not permitted')
            return real(pid)
        with patch.object(procid, '_procargs', denied):
            with self.assertRaisesRegex(ValueError, 'process inventory incomplete'):
                procid.attribution_inventory(os.getpid())
        real_getsid = procid._getsid

        def getsid_denied(pid):
            if pid == child.pid:
                raise procid.Denied('getsid: not permitted')
            return real_getsid(pid)
        with patch.object(procid, '_getsid', getsid_denied):
            with self.assertRaisesRegex(ValueError, 'process inventory incomplete'):
                procid.group_is_empty(os.getpgid(0) + 10 ** 6, os.getsid(0) + 10 ** 6)

    def test_unreadable_same_uid_ancestor_fails_the_positive_control(self):
        real = procid._procargs

        def sandboxed(pid):
            if pid == os.getppid():
                raise procid.Denied('sysctl(KERN_PROCARGS2): not permitted')
            return real(pid)
        with patch.object(procid, '_procargs', sandboxed):
            with self.assertRaisesRegex(ValueError, 'same-uid ancestor %d is unreadable' % os.getppid()):
                procid.inventory()

    def test_partial_snapshot_is_retried_never_used(self):
        real = procid._sysctl
        calls = []

        def enomem_once(mib, size):
            result, code, length, raw = real(mib, size)
            if mib == [procid.CTL_KERN, procid.KERN_PROC, procid.KERN_PROC_ALL] and size and not calls:
                calls.append(size)
                return -1, errno.ENOMEM, length - procid.KINFO_SIZE, raw[:-procid.KINFO_SIZE]
            return result, code, length, raw
        with patch.object(procid, '_sysctl', enomem_once):
            self.assertIn(os.getpid(), procid._snapshot())
        self.assertEqual(len(calls), 1)

        def always_enomem(mib, size):
            # The kernel fills what fits and reports ENOMEM: those records must never be used.
            result, code, length, raw = real(mib, size)
            if mib == [procid.CTL_KERN, procid.KERN_PROC, procid.KERN_PROC_ALL] and size:
                return -1, errno.ENOMEM, length - procid.KINFO_SIZE, raw[:-procid.KINFO_SIZE]
            return result, code, length, raw
        with patch.object(procid, '_sysctl', always_enomem):
            with self.assertRaisesRegex(ValueError, 'no complete snapshot'):
                procid._snapshot()

        def torn(mib, size):
            result, code, length, raw = real(mib, size)
            if mib == [procid.CTL_KERN, procid.KERN_PROC, procid.KERN_PROC_ALL] and size:
                return result, code, length - 4, raw[:-4]
            return result, code, length, raw
        with patch.object(procid, '_sysctl', torn):
            with self.assertRaisesRegex(ValueError, 'not a multiple of 648'):
                procid._snapshot()

    def test_zombie_in_the_worker_group_occupies_it(self):
        worker = self.spawn([sys.executable, '-c',
                             'import os, sys, time\npid = os.fork()\nif pid == 0:\n    os._exit(0)\n'
                             'print(pid, flush=True)\ntime.sleep(30)\n'],
                            start_new_session=True, stdout=subprocess.PIPE)
        zombie = int(worker.stdout.readline())
        wait_for(lambda: procid._kinfo(zombie).state == 'Z', 'the zombie')
        self.assertEqual(procid._kinfo(zombie).pgid, worker.pid)
        self.assertFalse(procid.group_is_empty(worker.pid, worker.pid, {worker.pid}))
        self.assertTrue(procid.group_is_empty(worker.pid, worker.pid, {worker.pid, zombie}))

    def test_zombie_with_unknown_session_occupies_through_its_parent(self):
        # The zombie left the worker's group; getsid() on a zombie fails (ESRCH), so its
        # session is unknown and only its parent ties it to the worker.
        worker = self.spawn([sys.executable, '-c',
                             'import os, sys, time\npid = os.fork()\nif pid == 0:\n    os.setpgid(0, 0)\n'
                             '    os._exit(0)\nprint(pid, flush=True)\ntime.sleep(30)\n'],
                            start_new_session=True, stdout=subprocess.PIPE)
        zombie = int(worker.stdout.readline())
        wait_for(lambda: procid._kinfo(zombie).state == 'Z', 'the zombie')
        self.assertEqual(procid._kinfo(zombie).pgid, zombie)
        with self.assertRaises(procid.Gone):
            procid._getsid(zombie)
        self.assertFalse(procid.group_is_empty(worker.pid, worker.pid, {worker.pid}))
        self.assertTrue(procid.group_is_empty(worker.pid, worker.pid, {worker.pid, zombie}))

    def test_live_member_of_the_worker_session_occupies_it(self):
        worker = self.spawn([sys.executable, '-c',
                             'import os, sys, time\npid = os.fork()\nif pid == 0:\n    os.setpgid(0, 0)\n'
                             '    time.sleep(30)\n    os._exit(0)\nprint(pid, flush=True)\ntime.sleep(30)\n'],
                            start_new_session=True, stdout=subprocess.PIPE)
        member = int(worker.stdout.readline())
        self.addCleanup(self.kill_quietly, member)
        wait_for(lambda: procid._kinfo(member).pgid == member, 'the new group')
        self.assertFalse(procid.group_is_empty(worker.pid, worker.pid, {worker.pid}))
        self.assertTrue(procid.group_is_empty(worker.pid, worker.pid, {worker.pid, member}))


if __name__ == '__main__':
    unittest.main()
