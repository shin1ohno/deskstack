"""Agy dispatch contract regressions; S4 extends actual allocator adapters."""
import unittest
import tempfile
import hashlib
import json
import os
import sys
import subprocess
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import agy
import placement
import tasks
from test_quota import owned_native_copy


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class AgyDispatchTest(unittest.TestCase):
    def test_eval_builder_uses_explicit_legacy_contract_without_live_starts(self):
        skill = Path(__file__).resolve().parent.parent
        builder = skill / 'evals' / 'build-fixtures.sh'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, temp, stub, output = [root / name for name in ('home', 'tmp', 'stub', 'output')]
            for path in (home, temp, stub):
                path.mkdir(mode=0o700)
            ruby = subprocess.check_output(['ruby', '-e', 'print RbConfig.ruby'], text=True)
            (stub / 'ruby').symlink_to(ruby)
            (stub / 'python3').symlink_to(Path(sys.executable).resolve())
            calls = root / 'forbidden-calls'
            for name in ('agy', 'codex', 'claude', 'herdr', 'hc', 'gh', 'curl', 'wget'):
                script = stub / name
                script.write_text('#!/bin/sh\nprintf "%s\\n" "$0" >> "$FORBIDDEN_CALLS"\nexit 99\n')
                script.chmod(0o700)
            env = dict(os.environ, HOME=str(home), TMPDIR=str(temp), PYTHONDONTWRITEBYTECODE='1',
                       FORBIDDEN_CALLS=str(calls), PATH=str(stub) + os.pathsep + '/usr/bin:/bin')
            result = subprocess.run(['bash', str(builder), '--output-root', str(output)], env=env,
                                    capture_output=True, text=True, timeout=300)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(calls.exists())
            task_files = list(output.glob('*/files/state/*/task.json'))
            self.assertEqual(len(task_files), 10)
            cases = {path.parents[3].name for path in task_files}
            self.assertEqual(len(cases), 8)
            harnesses = set()
            for path in task_files:
                task = json.loads(path.read_text())
                self.assertEqual(task['quota_policy'], 'legacy')
                self.assertEqual(task['workspace_mode'], 'no_repository')
                self.assertTrue(task['origin']['receipt_sha256'])
                attempt = task['attempts'][0]
                harnesses.add(attempt['kind'])
                self.assertEqual(attempt['execution_context']['source'], 'synthetic historical fixture')
                self.assertEqual(len(attempt['nonce']), 16)
                self.assertNotIn('native_start', attempt)
            self.assertEqual(harnesses, {'claude', 'codex'})
            missing = subprocess.run(['bash', str(builder)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(missing.returncode, 2)
            escape = root / 'escape'
            escape.mkdir(mode=0o700)
            other = root / 'other'
            other.mkdir(mode=0o700)
            (escape / 'blocked-on-dialog').symlink_to(other, target_is_directory=True)
            escaped = subprocess.run(['bash', str(builder), '--output-root', str(escape), 'blocked-on-dialog'],
                                     env=env, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(escaped.returncode, 0)
            self.assertIn('symlink', escaped.stderr)
            self.assertEqual(list(other.iterdir()), [])
            self.assertFalse(calls.exists())

    def test_unused_shell_binds_live_pid_start_and_sole_foreground(self):
        shell = subprocess.Popen(['/bin/sh', '-c', 'read value'], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(shell.stdin.close)
        self.addCleanup(shell.wait)
        self.addCleanup(shell.terminate)
        info = {'shell_pid': shell.pid, 'foreground_processes': [
            {'pid': shell.pid, 'argv': ['/bin/sh', '-c', 'read value']}]}
        proof = placement.attest_unused_shell(info)
        self.assertEqual(proof['pid'], shell.pid)
        self.assertTrue(proof['start_identity'])
        member = {'native_pane': 'w2:p2', 'terminal_id': 'terminal-2', 'allocation_id': 'allocation-2'}
        class Backend:
            def __init__(self):
                self.calls = 0
                self.changed = False
            def call(self, *args):
                self.calls += 1
                self_args = ('pane', 'process-info', '--pane', member['native_pane'])
                if args != self_args:
                    raise AssertionError(args)
                value = dict(info)
                if self.changed and self.calls == 2:
                    value['shell_pid'] = shell.pid + 1
                return {'result': {'process_info': value}}
        backend = Backend()
        saved = placement.capture_unused_shell(backend, member)
        self.assertEqual(saved['allocation_id'], member['allocation_id'])
        self.assertEqual(saved['start_identity'], proof['start_identity'])
        backend = Backend()
        backend.changed = True
        with self.assertRaisesRegex(ValueError, 'changed during'):
            placement.capture_unused_shell(backend, member)
        with self.assertRaisesRegex(ValueError, 'sole foreground'):
            placement.attest_unused_shell({**info, 'foreground_processes': info['foreground_processes'] * 2})
        with self.assertRaisesRegex(ValueError, 'executable differs'):
            placement.attest_unused_shell({**info, 'foreground_processes': [
                {'pid': shell.pid, 'argv': ['/bin/bash']}]})

    def test_live_process_proof_brackets_exact_native_argv(self):
        # A user-owned copy of `sleep` is the native process (CI interpreters are root-owned).
        import shutil
        directory = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, directory, True)
        executable = str(directory / 'native-sleep')
        owned_native_copy(executable)
        child = subprocess.Popen([executable, '60'])
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        import time
        time.sleep(.05)
        exe_stat = agy.executable_stat(executable)
        argv = [executable, '60']
        native = {'pid': child.pid, 'argv': argv}
        proof = placement.attest_live_process(executable, exe_stat, argv, lambda: dict(native))
        self.assertEqual(proof['pid'], child.pid)
        self.assertTrue(proof['start_identity'])
        self.assertEqual(proof['process_group'], os.getpgrp())
        self.assertEqual(proof['session'], os.getsid(0))
        with self.assertRaisesRegex(ValueError, 'argv differs'):
            placement.attest_live_process(executable, exe_stat, argv + ['--extra'], lambda: dict(native))
        with self.assertRaisesRegex(ValueError, 'executable differs'):
            placement.attest_live_process(executable, exe_stat, ['/bin/sh', *argv[1:]], lambda: dict(native))
        snapshots = iter([dict(native), {**native, 'pid': native['pid'] + 1}])
        with self.assertRaisesRegex(ValueError, 'changed during'):
            placement.attest_live_process(executable, exe_stat, argv, lambda: next(snapshots))
        with self.assertRaisesRegex(ValueError, 'stat changed'):
            placement.attest_live_process(executable, {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0}, argv, lambda: dict(native))
        with self.assertRaisesRegex(ValueError, 'stat is invalid'):
            placement.attest_live_process(executable, {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': True}, argv, lambda: dict(native))
        with tempfile.TemporaryDirectory() as temporary:
            launcher = Path(temporary) / 'codex'
            launcher.write_text('# inert launcher fixture\n')
            launcher.chmod(0o700)
            expected = ['codex', *argv[1:]]
            with patch.dict(os.environ, {'PATH': temporary + os.pathsep + os.environ['PATH']}):
                with self.assertRaisesRegex(ValueError, 'executable differs'):
                    placement.attest_live_process(executable, exe_stat, expected, lambda: dict(native))
                self.assertEqual(placement.attest_live_process(executable, exe_stat, expected, lambda: dict(native),
                                                               launcher=str(launcher))['pid'], child.pid)
                with self.assertRaisesRegex(ValueError, 'executable differs'):
                    placement.attest_live_process(executable, exe_stat, expected, lambda: dict(native),
                                                  launcher='/foreign/codex')
                (Path(temporary) / 'claude').symlink_to(launcher)
                with self.assertRaisesRegex(ValueError, 'executable differs'):
                    placement.attest_live_process(executable, exe_stat, ['claude', *argv[1:]],
                                                  lambda: dict(native), launcher=str(launcher))

    def _mise_shim_fixture(self):
        """Build a hermetic user-owned mise layout mirroring aqua agy and npm codex installs."""
        import shutil
        import time
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        home = root / 'home'
        installs = home / '.local/share/mise/installs'
        shims = home / '.local/share/mise/shims'
        local_bin = home / '.local/bin'
        targets = home / '.mise-targets'
        ver_dir = installs / 'aqua-google-antigravity-antigravity-cli/1.5.25'
        other_dir = installs / 'aqua-google-antigravity-antigravity-cli/1.5.15'
        codex_bin_dir = installs / 'npm-openai-codex/0.174.0/lib/node_modules/@openai/codex/bin'
        codex_entry_dir = installs / 'npm-openai-codex/0.174.0/bin'
        for directory in (home, home / '.local', home / '.local/share', home / '.local/share/mise',
                          installs, shims, local_bin, targets, ver_dir.parent, ver_dir, other_dir,
                          installs / 'npm-openai-codex', installs / 'npm-openai-codex/0.174.0',
                          installs / 'npm-openai-codex/0.174.0/lib',
                          installs / 'npm-openai-codex/0.174.0/lib/node_modules',
                          installs / 'npm-openai-codex/0.174.0/lib/node_modules/@openai',
                          installs / 'npm-openai-codex/0.174.0/lib/node_modules/@openai/codex',
                          codex_bin_dir, codex_entry_dir):
            directory.mkdir(parents=True, exist_ok=True)
            directory.chmod(0o700)
        # Keep the `native-sleep` basename: Ubuntu 26.04 ships uutils multicall sleep.
        executable = ver_dir / 'native-sleep'
        other_exe = other_dir / 'native-sleep'
        for dst in (executable, other_exe):
            owned_native_copy(dst)
        ver_agy = ver_dir / 'agy'
        ver_agy.symlink_to('native-sleep')
        other_agy = other_dir / 'agy'
        other_agy.symlink_to('native-sleep')
        latest_dir = ver_dir.parent / 'latest'
        latest_dir.symlink_to('./1.5.25')
        latest_agy = latest_dir / 'agy'
        codex_launcher = codex_bin_dir / 'codex.js'
        codex_launcher.write_text('#!/bin/sh\n# inert codex launcher fixture\n')
        codex_launcher.chmod(0o700)
        (codex_entry_dir / 'codex').symlink_to('../lib/node_modules/@openai/codex/bin/codex.js')
        (installs / 'npm-openai-codex/latest').symlink_to('./0.174.0')
        codex_latest = installs / 'npm-openai-codex/latest/bin/codex'
        mise_bin = local_bin / 'mise'
        mise_bin.write_text(
            '#!/bin/sh\n'
            'tool=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in\n'
            '    which|--) shift ;;\n'
            '    *) tool="$1"; break ;;\n'
            '  esac\n'
            'done\n'
            '[ -n "$tool" ] && [ -f "$HOME/.mise-targets/$tool" ] || exit 1\n'
            'cat "$HOME/.mise-targets/$tool"\n'
        )
        mise_bin.chmod(0o700)
        (targets / 'agy').write_text(str(latest_agy) + '\n')
        (targets / 'codex').write_text(str(codex_latest) + '\n')
        (shims / 'agy').symlink_to(mise_bin)
        (shims / 'codex').symlink_to(mise_bin)
        child = subprocess.Popen([str(executable), '60'])
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        time.sleep(.05)
        self.assertIsNone(child.poll(), 'fixture sleep process exited prematurely')
        return {
            'root': root, 'home': home, 'installs': installs, 'shims': shims, 'targets': targets,
            'mise_bin': mise_bin, 'executable': executable, 'exe_stat': agy.executable_stat(executable),
            'ver_dir': ver_dir, 'ver_agy': ver_agy, 'latest_dir': latest_dir, 'latest_agy': latest_agy,
            'other_dir': other_dir, 'other_exe': other_exe, 'other_agy': other_agy,
            'codex_launcher': codex_launcher, 'child': child,
        }

    def test_live_process_proof_accepts_mise_shim_and_codex_launcher_shim(self):
        fx = self._mise_shim_fixture()
        shim_path = str(fx['shims']) + os.pathsep + '/usr/bin:/bin'
        with patch.object(Path, 'home', return_value=fx['home']), \
                patch.dict(os.environ, {'PATH': shim_path}):
            for live_argv0 in (str(fx['latest_agy']), str(fx['ver_agy']), 'agy'):
                with self.subTest(live_argv0=live_argv0):
                    native = {'pid': fx['child'].pid, 'argv': [live_argv0, '60']}
                    proof = placement.attest_live_process(
                        str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native))
                    self.assertEqual(proof['pid'], fx['child'].pid)
                    proof_with_recipe_path = placement.attest_live_process(
                        str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                        search_path=shim_path, cwd=str(fx['root']))
                    self.assertEqual(proof_with_recipe_path['pid'], fx['child'].pid)
            codex_native = {'pid': fx['child'].pid, 'argv': [str(fx['executable']), '60']}
            codex_proof = placement.attest_live_process(
                str(fx['executable']), fx['exe_stat'], ['codex', '60'], lambda: dict(codex_native),
                launcher=str(fx['codex_launcher']), search_path=shim_path, cwd=str(fx['root']))
            self.assertEqual(codex_proof['pid'], fx['child'].pid)
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['codex', '60'], lambda: dict(codex_native),
                    search_path=shim_path, cwd=str(fx['root']))
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['codex', '60'], lambda: dict(codex_native),
                    launcher='/foreign/codex', search_path=shim_path, cwd=str(fx['root']))
            (fx['shims'] / 'claude').symlink_to(fx['mise_bin'])
            (fx['targets'] / 'claude').write_text(str(fx['codex_launcher']) + '\n')
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['claude', '60'], lambda: dict(codex_native),
                    launcher=str(fx['codex_launcher']), search_path=shim_path, cwd=str(fx['root']))

    def test_live_process_proof_resolves_symlinks_via_frozen_recipe_path(self):
        fx = self._mise_shim_fixture()
        with patch.object(Path, 'home', return_value=fx['home']), \
                patch.dict(os.environ, {'PATH': str(fx['other_dir']) + os.pathsep + '/usr/bin:/bin'}):
            for label, recipe_dir, live_argv0 in (
                ('latest_abs', fx['latest_dir'], str(fx['latest_agy'])),
                ('latest_rel', fx['latest_dir'], 'agy'),
                ('version_abs', fx['ver_dir'], str(fx['ver_agy'])),
                ('version_rel', fx['ver_dir'], 'agy'),
            ):
                with self.subTest(case=label):
                    native = {'pid': fx['child'].pid, 'argv': [live_argv0, '60']}
                    try:
                        proof = placement.attest_live_process(
                            str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                            search_path=str(recipe_dir) + os.pathsep + '/usr/bin:/bin', cwd=str(fx['root']))
                    except ValueError as error:
                        self.fail('valid symlink resolution via frozen recipe PATH was refused: ' + str(error))
                    self.assertEqual(proof['pid'], fx['child'].pid)
        with patch.object(Path, 'home', return_value=fx['home']), \
                patch.dict(os.environ, {'PATH': str(fx['ver_dir']) + os.pathsep + '/usr/bin:/bin'}):
            native = {'pid': fx['child'].pid, 'argv': [str(fx['latest_agy']), '60']}
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                    search_path=str(fx['other_dir']) + os.pathsep + '/usr/bin:/bin', cwd=str(fx['root']))

    def test_live_process_proof_mise_shim_refuses_tampering_and_drift(self):
        import time
        fx = self._mise_shim_fixture()
        shim_path = str(fx['shims']) + os.pathsep + '/usr/bin:/bin'
        native = {'pid': fx['child'].pid, 'argv': [str(fx['latest_agy']), '60']}
        with patch.object(Path, 'home', return_value=fx['home']), \
                patch.dict(os.environ, {'PATH': shim_path}):
            # Positive control: valid mise shim passes before each tampering refusal.
            self.assertEqual(placement.attest_live_process(
                str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native))['pid'],
                fx['child'].pid)
            # Shim resolves to a different version inside installs.
            (fx['targets'] / 'agy').write_text(str(fx['other_agy']) + '\n')
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                    search_path=shim_path, cwd=str(fx['root']))
            # Shim target escapes mise installs via an outside symlink to the same binary.
            outside_link = fx['root'] / 'outside-agy'
            outside_link.symlink_to(fx['executable'])
            (fx['targets'] / 'agy').write_text(str(outside_link) + '\n')
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                    search_path=shim_path, cwd=str(fx['root']))
            (fx['targets'] / 'agy').write_text(str(fx['latest_agy']) + '\n')
            # Foreign symlink outside ~/.local/share/mise/shims pointing to mise is not unwrapped.
            fake_shims = fx['root'] / 'fake-shims'
            fake_shims.mkdir(mode=0o700)
            (fake_shims / 'agy').symlink_to(fx['mise_bin'])
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                    search_path=str(fake_shims) + os.pathsep + '/usr/bin:/bin', cwd=str(fx['root']))
            # World-writable shims directory is refused.
            fx['shims'].chmod(0o777)
            try:
                with self.assertRaisesRegex(ValueError, 'executable differs'):
                    placement.attest_live_process(
                        str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                        search_path=shim_path, cwd=str(fx['root']))
            finally:
                fx['shims'].chmod(0o700)
            # Symlinked mise binary is refused.
            real_mise = fx['root'] / 'real-mise'
            fx['mise_bin'].rename(real_mise)
            fx['mise_bin'].symlink_to(real_mise)
            try:
                with self.assertRaisesRegex(ValueError, 'executable differs'):
                    placement.attest_live_process(
                        str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                        search_path=shim_path, cwd=str(fx['root']))
            finally:
                fx['mise_bin'].unlink()
                real_mise.rename(fx['mise_bin'])
            # Live PID running a different binary is refused even if argv[0] and shim match.
            other_child = subprocess.Popen([str(fx['other_exe']), '60'])
            self.addCleanup(other_child.wait)
            self.addCleanup(other_child.terminate)
            time.sleep(.05)
            self.assertIsNone(other_child.poll(), 'fixture other sleep process exited prematurely')
            spoofed = {'pid': other_child.pid, 'argv': [str(fx['latest_agy']), '60']}
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(spoofed),
                    search_path=shim_path, cwd=str(fx['root']))
            # Changed stat, argv mismatch, changed foreground, and missing cwd are all refused.
            with self.assertRaisesRegex(ValueError, 'stat changed'):
                placement.attest_live_process(
                    str(fx['executable']), {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0},
                    ['agy', '60'], lambda: dict(native), search_path=shim_path, cwd=str(fx['root']))
            with self.assertRaisesRegex(ValueError, 'argv differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60', '--extra'],
                    lambda: dict(native), search_path=shim_path, cwd=str(fx['root']))
            snapshots = iter([dict(native), {**native, 'pid': native['pid'] + 1}])
            with self.assertRaisesRegex(ValueError, 'changed during'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60'],
                    lambda: next(snapshots), search_path=shim_path, cwd=str(fx['root']))
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.attest_live_process(
                    str(fx['executable']), fx['exe_stat'], ['agy', '60'], lambda: dict(native),
                    search_path=shim_path, cwd=str(fx['root'] / 'missing-cwd'))

    def test_parser_accepts_herdr1_and_default_plan_fields(self):
        args = tasks.parser().parse_args(['attempt', '0011223344556677', '--owner', 'controller',
                                          '--kind', 'agy', '--model', 'gemini-4-hydrogen-medium',
                                          '--effort', 'medium', '--reason', 'test', '--route', 'herdr1',
                                          '--profile', 'dev', '--default-plan', '/tmp/plan'])
        self.assertEqual((args.kind, args.route, args.default_plan), ('agy', 'herdr1', '/tmp/plan'))
        for command, suffix in [('helper-open', ['--herdr-session', 'fixture']),
                                ('helper-delegate', ['--herdr-session', 'fixture', '--attempt', '1', '--nonce', 'x']),
                                ('helper', ['--pane', 'p1', '--terminal-id', 't1'])]:
            helper = tasks.parser().parse_args([command, '0011223344556677', '--owner', 'controller',
                                                '--kind', 'agy', *suffix])
            self.assertEqual(helper.kind, 'agy')

    def test_catalog_accepts_old_and_current_labels_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / 'native-agy'
            executable.write_bytes(b'inert native fixture')
            executable.chmod(0o700)
            stat = agy.executable_stat(executable)
            def check(model, effort, label):
                path = root / 'catalog.json'
                path.write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
                                            'executable_stat': stat, 'models': [{'id': model, 'label': label}]}))
                return agy.catalog(path, model, effort)
            for model, effort, name in (('gemini-4-neon-xhigh', 'xhigh', 'Neon (XHigh)'),
                                        ('gemini-4-hydrogen-high', 'high', 'Hydrogen (High)')):
                for prefix in ('Gemini 4 ', 'Gemini '):
                    with self.subTest(model=model, prefix=prefix):
                        self.assertEqual(check(model, effort, prefix + name)['native_executable'], str(executable))
            for label in ('Gemini Carbon (XHigh)', 'Gemini 5 Neon (XHigh)', 'Gemini Neon (High)', 'Gemini Hydrogen (XHigh)'):
                with self.subTest(label=label):
                    with self.assertRaises(ValueError):
                        check('gemini-4-neon-xhigh', 'xhigh', label)

    def test_launch_freezes_original_and_turn_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'starting',
                    'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'cwd': directory,
                    'origin': {'receipt_sha256': 'a' * 64},
                    'attempts': [{'number': 1, 'nonce': '1234567890abcdef', 'agent': 'worker', 'kind': 'agy', 'route': 'herdr1', 'model': 'gemini-4-hydrogen-medium',
                                  'effort': 'medium', 'profile': 'dev', 'execution_context': {'execution_cwd': directory}}]}
            task_dir = root / task['id']
            task_dir.mkdir()
            executable = task_dir / 'native-agy'
            executable.write_bytes(b'inert native fixture')
            executable.chmod(0o700)
            orig_stat = executable.stat()
            native_stat = agy.executable_stat(executable)
            catalog = task_dir / 'catalog.json'
            catalog.write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
                                           'executable_stat': native_stat, 'models': [
                                               {'id': 'gemini-4-hydrogen-medium', 'label': 'Gemini 4 Hydrogen (Medium)'}]}))
            attempt = task['attempts'][0]
            attempt['default_launch_plan'] = {'harness': 'agy', 'route': 'herdr1', 'cwd': directory,
                'profile': 'dev', 'model': attempt['model'], 'effort': 'medium', 'reason': 'fixture',
                'task_id': task['id'], 'owner_epoch': placement.owner_epoch(task),
                'origin_receipt_sha256': 'a' * 64, 'profile_isolated': False,
                'launch_ready': False, 'native_route_supported': True, 'profile_file': None,
                'instruction_bytes': None, 'instruction_sha256': None,
                'argv': ['agy', '--model', attempt['model'], '--effort', 'medium'],
                'env_set': {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'},
                'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL'], 'catalog_path': str(catalog),
                'catalog_sha256': hashlib.sha256(catalog.read_bytes()).hexdigest(),
                'native_executable': str(executable), 'native_executable_stat': native_stat}
            plan_file = task_dir / 'plan.json'
            plan_file.write_text(json.dumps(attempt['default_launch_plan']))
            reservation = SimpleNamespace(plan=None, default_plan=str(plan_file), reuse_agent=False,
                                          route='herdr1', profile='dev', model=attempt['model'], effort='medium')
            frozen_path, frozen_plan = tasks.freeze_agy_plan(root, task, reservation, None)
            self.assertEqual(frozen_plan, attempt['default_launch_plan'])
            plan_file.write_text('{"harness":"foreign"}')
            reservation.reuse_agent = True
            try:
                reused = tasks.freeze_agy_plan(root, task, reservation,
                    {'default_plan': frozen_path, 'default_launch_plan': frozen_plan})[1]
            except ValueError as error:
                self.fail('reuse did not retain the frozen snapshot: ' + str(error))
            self.assertEqual(reused, frozen_plan)
            reservation.default_plan = str(task_dir / 'other.json')
            with self.assertRaisesRegex(ValueError, 'cannot change'):
                tasks.freeze_agy_plan(root, task, reservation,
                    {'default_plan': frozen_path, 'default_launch_plan': frozen_plan})
            tasks.save_task(root, task)
            unchecked = tasks.parser().parse_args(['launch-command', task['id'], '--owner', 'controller',
                                                   '--prompt', 'hello'])
            with self.assertRaisesRegex(ValueError, 'registered selection source is missing or foreign'):
                tasks.run(unchecked, root)
            self.assertNotIn('turn_launch_request', tasks.read_task(root, task['id'])['attempts'][0])
            with patch.object(placement, 'verify_auto_dispatch', return_value=True, create=True):
                self.assertTrue(placement.recheck_dispatch(root, task, attempt, SimpleNamespace(kind=None)))
                executable.write_bytes(b'replaced native fixture')
                with self.assertRaisesRegex(ValueError, 'executable stat changed'):
                    placement.recheck_dispatch(root, task, attempt, SimpleNamespace(kind=None))
                executable.write_bytes(b'inert native fixture')
                os.utime(executable, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
            def call(prompt):
                with patch.object(placement, 'verify_auto_dispatch', return_value=True, create=True):
                    return tasks.run(tasks.parser().parse_args(['launch-command', task['id'], '--owner',
                                                                 'controller', '--prompt', prompt]), root)
            launch = call('hello')
            self.assertEqual(launch['argv'][-2:], ['--prompt-interactive', 'hello'])
            launch_file = task_dir / 'launch.json'
            launch_file.write_text(json.dumps(launch))
            launch_args = SimpleNamespace(hc_session=None, launch_file=str(launch_file))
            current = tasks.read_task(root, task['id'])
            self.assertEqual(placement.launch_recipe(root, current, current['attempts'][0], launch_args)['argv'], launch['argv'])
            changed = dict(launch, argv=launch['argv'] + ['--print'])
            launch_file.write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, 'differs from frozen'):
                placement.launch_recipe(root, current, current['attempts'][0], launch_args)
            changed = dict(launch, env_set={})
            launch_file.write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, 'differs from frozen'):
                placement.launch_recipe(root, current, current['attempts'][0], launch_args)
            changed = dict(launch, env_unset=[])
            launch_file.write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, 'differs from frozen'):
                placement.launch_recipe(root, current, current['attempts'][0], launch_args)
            with self.assertRaisesRegex(ValueError, 'requires its task-contained launch file'):
                placement.launch_recipe(root, current, current['attempts'][0], SimpleNamespace(hc_session=None, launch_file=None))
            # On hc, launch-command injects controller PATH and launch_recipe checks it.
            hc_task = json.loads(json.dumps(current))
            hc_task['attempts'][0]['route'] = 'hc'
            hc_task['attempts'][0]['default_launch_plan']['route'] = 'hc'
            hc_task['attempts'][0].pop('turn_launch_request', None)
            hc_task['attempts'][0].pop('original_launch_request', None)
            tasks.save_task(root, hc_task)
            hc_launch = call('hello')
            self.assertEqual(hc_launch['env_set'].get('PATH'), os.environ['PATH'])
            hc_file = task_dir / 'launch-hc.json'
            hc_file.write_text(json.dumps(hc_launch))
            hc_current = tasks.read_task(root, task['id'])
            try:
                hc_recipe = placement.launch_recipe(root, hc_current, hc_current['attempts'][0],
                                                    SimpleNamespace(hc_session='fixture', launch_file=str(hc_file)))
            except ValueError as error:
                self.fail('valid hc agy launch recipe was refused: ' + str(error))
            self.assertEqual(hc_recipe['env_set'].get('PATH'), os.environ['PATH'])
            hc_file.write_text(json.dumps(dict(hc_launch, env_set={**hc_launch['env_set'], 'PATH': '/tampered'})))
            with self.assertRaisesRegex(ValueError, 'differs from frozen'):
                placement.launch_recipe(root, hc_current, hc_current['attempts'][0],
                                        SimpleNamespace(hc_session='fixture', launch_file=str(hc_file)))
            tasks.save_task(root, current)
            executable.write_bytes(b'replaced native fixture')
            with self.assertRaisesRegex(ValueError, 'executable stat changed'):
                call('hello')
            executable.write_bytes(b'inert native fixture')
            os.utime(executable, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
            altered = tasks.read_task(root, task['id'])
            altered['attempts'][0]['default_launch_plan']['task_id'] = 'ffffffffffffffff'
            tasks.save_task(root, altered)
            with self.assertRaisesRegex(ValueError, 'differs from task'):
                call('hello')
            altered['attempts'][0]['default_launch_plan']['task_id'] = task['id']
            altered['attempts'][0]['default_launch_plan']['profile_isolated'] = 0
            tasks.save_task(root, altered)
            with self.assertRaisesRegex(ValueError, 'differs from task'):
                call('hello')
            altered['attempts'][0]['default_launch_plan']['profile_isolated'] = False
            tasks.save_task(root, altered)
            original_catalog = catalog.read_text()
            catalog.write_text(original_catalog + '\n')
            with self.assertRaisesRegex(ValueError, 'catalog or native executable changed'):
                call('hello')
            catalog.write_text(original_catalog)
            with self.assertRaisesRegex(ValueError, 'frozen'):
                call('changed')
            saved = tasks.read_task(root, task['id'])['attempts'][0]
            self.assertEqual(saved['original_launch_request']['prompt'], 'hello')
            self.assertEqual(saved['turn_launch_request']['prompt'], 'hello')
            saved_task = tasks.read_task(root, task['id'])
            second = dict(saved, number=2, reuse=True, resume_session='63203c83-4313-414d-a39a-981ab955448c')
            second.pop('turn_launch_request')
            second.pop('original_launch_request')
            saved_task['attempts'].append(second)
            tasks.save_task(root, saved_task)
            self.assertEqual(call('follow up')['argv'][-1], 'follow up')
            with self.assertRaisesRegex(ValueError, 'frozen'):
                call('changed follow up')

    def test_resume_argv_cannot_use_positional_or_alias_prompt(self):
        session = '63203c83-4313-414d-a39a-981ab955448c'
        argv = agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', 'hello', session)
        self.assertEqual(argv[1:3], ['--conversation', session])
        self.assertEqual(argv[-2:], ['--prompt-interactive', 'hello'])
        self.assertNotIn('--print', argv)
        self.assertNotIn('--continue', argv)
        self.assertEqual(placement.process_facts(argv)['native_session'], session)
        self.assertIsNone(placement.process_facts(['agy', '--conversation', '-' * 36])['native_session'])

    def test_bind_requires_local_route_and_managed_native_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'starting',
                    'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'history': [],
                    'attempts': [{'number': 1, 'kind': 'agy', 'route': 'agent', 'pane': None}]}
            tasks.save_task(root, task)
            args = tasks.parser().parse_args(['bind', task['id'], '--owner', 'controller', '--pane', 'w1:p1'])
            with self.assertRaisesRegex(ValueError, 'local hc or herdr1'):
                tasks.run(args, root)
            for route in ('herdr1', 'hc'):
                task['attempts'][0]['route'] = route
                tasks.save_task(root, task)
                with patch.object(placement, 'verify_auto_dispatch', return_value=True, create=True):
                    with self.assertRaisesRegex(ValueError, 'receipted allocation'):
                        tasks.run(args, root)
            self.assertIsNone(tasks.read_task(root, task['id'])['attempts'][0]['pane'])

    def test_remote_routes_refuse_before_any_dispatch_or_allocation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'starting',
                    'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'history': [],
                    'attempts': [{'number': 1, 'kind': 'agy', 'route': 'agent', 'pane': None}]}
            tasks.save_task(root, task)
            cases = [('launch-command', ['--prompt', 'hello']),
                     ('bind', ['--pane', 'w1:p1']),
                     ('worker-open', ['--hc-session', 'fixture']),
                     ('helper-open', ['--hc-session', 'fixture']),
                     ('helper', ['--pane', 'w1:p2', '--terminal-id', 't2', '--kind', 'shell'])]
            for command, options in cases:
                args = tasks.parser().parse_args([command, task['id'], '--owner', 'controller', *options])
                with self.subTest(command=command), self.assertRaisesRegex(ValueError, 'local hc or herdr1'):
                    tasks.run(args, root)
            task['attempts'][0]['route'] = 'hc'
            tasks.save_task(root, task)
            for remote_args in (['worker-open', task['id'], '--owner', 'controller', '--hc-session', 'fixture', '--machine', 'm1'],
                                ['worker-open', task['id'], '--owner', 'controller', '--hc-session', 'fixture', '--remote-cwd', '/srv/repo']):
                args = tasks.parser().parse_args(remote_args)
                with self.subTest(remote=remote_args[-2]), self.assertRaisesRegex(ValueError, 'local hc or herdr1'):
                    tasks.run(args, root)
            self.assertEqual(tasks.read_task(root, task['id']), task)

    def frozen_agy(self, directory):
        """A task-local default snapshot built from the plan shape bin/worker-profile writes."""
        root = Path(directory)
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'starting', 'contract': 'envelope-v1',
                'quota_policy': 'auto-v1', 'cwd': directory, 'origin': {'receipt_sha256': 'a' * 64},
                'history': [], 'attempts': []}
        task_dir = root / task['id']
        task_dir.mkdir()
        executable = task_dir / 'native-agy'
        executable.write_bytes(b'inert native fixture')
        executable.chmod(0o700)
        exe_stat = agy.executable_stat(executable)
        catalog = task_dir / 'catalog.json'
        catalog.write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
            'executable_stat': exe_stat, 'models': [{'id': 'gemini-4-hydrogen-medium',
                                                     'label': 'Gemini 4 Hydrogen (Medium)'}]}))
        plan = {'harness': 'agy', 'route': 'herdr1', 'cwd': directory, 'profile': 'dev',
                'model': 'gemini-4-hydrogen-medium', 'effort': 'medium', 'reason': 'owner agy cell',
                'task_id': task['id'], 'owner_epoch': placement.owner_epoch(task), 'origin_receipt_sha256': 'a' * 64,
                'profile_isolated': False, 'launch_ready': False, 'native_route_supported': True,
                'profile_file': None, 'instruction_bytes': None, 'instruction_sha256': None,
                'argv': ['agy', '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium'],
                'env_set': {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}, 'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL'],
                'catalog_path': str(catalog), 'catalog_sha256': hashlib.sha256(catalog.read_bytes()).hexdigest(),
                'native_executable': str(executable), 'native_executable_stat': exe_stat}
        plan_file = task_dir / 'plan.json'
        plan_file.write_text(json.dumps(plan))
        return root, task, plan, plan_file

    def test_agy_prompt_and_resume_use_native_flags_once(self):
        session = '63203c83-4313-414d-a39a-981ab955448c'
        fresh = agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', 'first turn')
        self.assertEqual(fresh, ['agy', '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium',
                                 '--log-file', '/safe/log', '--prompt-interactive', 'first turn'])
        self.assertEqual(fresh.count('--prompt-interactive'), 1)
        self.assertEqual(fresh.count('first turn'), 1)
        resumed = agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', 'next turn', session)
        self.assertEqual(resumed[:3], ['agy', '--conversation', session])
        self.assertEqual(resumed[-2:], ['--prompt-interactive', 'next turn'])
        self.assertNotIn('first turn', resumed)
        for word in ('resume', '--resume', '--continue', '--print', '-p'):
            self.assertNotIn(word, resumed)
        self.assertEqual(resumed.count(session), 1)
        for bad in ('', None):
            with self.subTest(prompt=bad), self.assertRaises(ValueError):
                agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', bad)
        for bad in ('resume', session.upper(), 'last', '-' * 36):
            with self.subTest(session=bad), self.assertRaises(ValueError):
                agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', 'turn', bad)
        with self.assertRaises(ValueError):
            agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', 'relative/log', 'turn')

    def test_agy_inherits_policy_and_refuses_extra_options(self):
        with tempfile.TemporaryDirectory() as directory:
            root, task, plan, _ = self.frozen_agy(directory)
            for options in (['--mode', 'auto'], ['--dangerously-skip-permissions'], ['--sandbox', 'none'],
                            ['--trust', directory], ['--yolo'], ['--settings', '/tmp/x.json'], ['--anything']):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'must be empty'):
                    tasks.validate_launch_options(root, task, 'agy', options)
            self.assertIsNone(tasks.validate_launch_options(root, task, 'agy', []))
            argv = agy.launch_argv(plan['argv'][0], plan['model'], plan['effort'], '/safe/log', 'turn')
            for flag in ('--mode', 'auto', '--dangerously-skip-permissions', '--sandbox', '--trust', '--yolo'):
                self.assertNotIn(flag, argv)
            attempt = {'route': 'herdr1', 'profile': 'dev', 'model': plan['model'], 'effort': plan['effort']}
            for extra in (['--mode', 'auto'], ['--dangerously-skip-permissions'], ['--approval-mode', 'yolo']):
                with self.subTest(frozen=extra), self.assertRaisesRegex(ValueError, 'differs'):
                    agy.verify_frozen_plan(root, task, dict(attempt, default_launch_plan=dict(plan, argv=plan['argv'] + extra)),
                                           placement.owner_epoch(task))
            agy.verify_frozen_plan(root, task, dict(attempt, default_launch_plan=plan), placement.owner_epoch(task))

    def test_agy_reuse_uses_snapshot_and_same_owner_route_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root, task, plan, plan_file = self.frozen_agy(directory)
            fresh = SimpleNamespace(plan=None, default_plan=str(plan_file), reuse_agent=False, route='herdr1',
                                    profile='dev', model=plan['model'], effort=plan['effort'])
            path, frozen = tasks.freeze_agy_plan(root, task, fresh, None)
            previous = {'default_plan': path, 'default_launch_plan': frozen}
            # The mutable file changes after reservation; reuse keeps the frozen snapshot.
            plan_file.write_text(json.dumps(dict(plan, env_set={}, argv=plan['argv'] + ['--mode', 'auto'])))
            reuse = SimpleNamespace(**dict(vars(fresh), reuse_agent=True, default_plan=None))
            try:
                self.assertEqual(tasks.freeze_agy_plan(root, task, reuse, previous)[1], frozen)
            except ValueError as error:
                self.fail('reuse reloaded the mutable plan: ' + str(error))
            for field, value in (('route', 'hc'), ('profile', 'writing'), ('model', 'gemini-4-hydrogen-high'),
                                 ('effort', 'high')):
                changed = SimpleNamespace(**dict(vars(reuse), **{field: value}))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    tasks.freeze_agy_plan(root, task, changed, previous)
            with self.assertRaisesRegex(ValueError, 'cannot change'):
                tasks.freeze_agy_plan(root, task, SimpleNamespace(**dict(vars(reuse), default_plan=str(plan_file) + '.x')),
                                      previous)
            with self.assertRaisesRegex(ValueError, 'previous native-default snapshot'):
                tasks.freeze_agy_plan(root, task, reuse, None)
            for key, value in (('env_set', {}), ('argv', plan['argv'] + ['--mode', 'auto'])):
                with self.subTest(snapshot=key), self.assertRaises(ValueError):
                    tasks.freeze_agy_plan(root, task, reuse, {'default_plan': path,
                                                              'default_launch_plan': dict(frozen, **{key: value})})
            # A new owner epoch (handoff) invalidates the snapshot's owner binding.
            moved = dict(task, owner='other-controller')
            with self.assertRaises(ValueError):
                tasks.freeze_agy_plan(root, moved, reuse, previous)
            # A reused worker never invents a session: the argv takes only a verified UUID.
            with self.assertRaises(ValueError):
                agy.launch_argv('agy', plan['model'], plan['effort'], '/safe/log', 'turn', 'invented-session')


SCRIPTS = Path(__file__).resolve().parent
SKILL = SCRIPTS.parent
COOKBOOK = SKILL.parents[2]
REPO = COOKBOOK.parents[1]
# f7fe2ec deploy list plus references/procedures.md (#1329) and the 6 split dispatch references.
UPSTREAM_DEPLOY = {'SKILL.md', 'agents/openai.yaml', 'references/agy.md', 'references/brief.md',
                   'references/dispatch.md', 'references/hc-route.md', 'references/herdr1-route.md',
                   'references/ledger.md', 'references/linear.md', 'references/procedures.md',
                   'references/profiles.md', 'references/remote.md', 'references/report.md',
                   'references/skills.md', 'references/supervision-handoff.md', 'scripts/board.rb', 'scripts/inbox.py',
                   'scripts/placement.py', 'scripts/prune.py', 'scripts/takeover.py', 'scripts/tasks.py'}
# references/dispatch.md work-type rows: agy prioritized on auto-v1, CoS itself stays Claude.
F7FE2EC_ROWS = """\
| CoS itself | Claude | opus / high | none |
| Implementation, well specified | agy | sonnet / medium | gpt-6.1-sol / high |
| Implementation, ambiguous, multi-file or migration | agy | opus / high (xhigh over 30 min) | plan stage gpt-6.1-sol / xhigh, then build stage gpt-6.1-terra / medium; a fix after a failed check or review gpt-6.1-terra / high |
| Implementation, exacting | agy | opus / high (xhigh over 30 min) | gpt-6.1-sol / max |
| Small edits, extraction | either | haiku / medium | gpt-6-luna / low, raise up to high |
| Review, security | the harness the author did not use | opus / high | gpt-6.1-sol / high |
| Research, many sources | agy | readers haiku / medium; synthesis opus / high | none |
| Documents, PRDs | agy | opus / high | none |
| Operations, infrastructure changes | either | opus / high | gpt-6.1-sol / high |
| Daily admin (mail, calendar) | agy | haiku / medium | none |
| Checkable output (tests, verifier) | either | the row's model at low; re-run failures at high | same |
"""
# Plan d2ee6e7745c449f4 section 2 expanded agy column (owner decision 2026-11-30), with the
# hydrogen alternatives on the neon cells (owner decision 2026-12-21).
OWNER_AGY = {
    'CoS itself': 'none (not used)',
    'Implementation, well specified': 'gemini-4-hydrogen-medium / medium',
    'Implementation, ambiguous, multi-file or migration': 'plan gemini-4-neon-xhigh / xhigh, else gemini-4-neon-high / high, else gemini-4-hydrogen-high / high; build gemini-4-hydrogen-medium / medium; failed-check fix gemini-4-hydrogen-high / high',
    'Implementation, exacting': 'gemini-4-neon-xhigh / xhigh, else gemini-4-neon-high / high, else gemini-4-hydrogen-high / high',
    'Small edits, extraction': 'gemini-4-hydrogen-medium / medium',
    'Review, security': 'gemini-4-neon-high / high, else gemini-4-hydrogen-high / high',
    'Research, many sources': 'readers gemini-4-hydrogen-medium / medium; synthesis gemini-4-neon-high / high, else gemini-4-hydrogen-high / high',
    'Documents, PRDs': 'gemini-4-neon-high / high, else gemini-4-hydrogen-high / high',
    'Operations, infrastructure changes': 'gemini-4-hydrogen-high / high',
    'Daily admin (mail, calendar)': 'gemini-4-hydrogen-medium / medium',
    'Checkable output (tests, verifier)': 'gemini-4-hydrogen-low / low; failed check gemini-4-hydrogen-high / high',
}


def table_rows(text, header):
    lines = text.splitlines()
    start = lines.index(header)
    rows = []
    for line in lines[start + 2:]:
        if not line.startswith('| '):
            break
        rows.append([cell.strip() for cell in line.strip().strip('|').split(' | ')])
    return rows


def step_block(workflow, name):
    lines = workflow.splitlines()
    start = lines.index('    - name: ' + name)
    end = next((index for index in range(start + 1, len(lines)) if lines[index].startswith('    - name: ')), len(lines))
    return '\n'.join(lines[start:end])


class DeploymentContractTest(unittest.TestCase):
    """D01-D03: deployed modules, CI mutation step and dispatch cells come from the actual files."""

    def test_every_sibling_module_a_deployed_script_imports_is_deployed(self):
        import ast
        recipe = (COOKBOOK / 'chief-of-staff-skill.rb').read_text()
        deployed = __import__('re').findall(r'%w\(([^)]*)\)\.each do \|file_name\|', recipe)[0].split()
        siblings = {path.stem for path in SCRIPTS.glob('*.py')}
        self.assertIn('procid', siblings)
        missing, checked = set(), 0
        for name in deployed:
            if not name.endswith('.py'):
                continue
            checked += 1
            for node in ast.walk(ast.parse((SKILL / name).read_text(), name)):
                if isinstance(node, ast.Import):
                    modules = [alias.name.split('.')[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    modules = [node.module.split('.')[0]]
                else:
                    continue
                missing.update('scripts/%s.py imported by %s' % (module, name) for module in modules
                               if module in siblings and 'scripts/%s.py' % module not in deployed)
        self.assertGreater(checked, 20)
        self.assertEqual(sorted(missing), [])

    def test_new_quota_modules_are_deployed_without_policy_resources(self):
        recipe = (COOKBOOK / 'chief-of-staff-skill.rb').read_text()
        lists = [match.split() for match in __import__('re').findall(r'%w\(([^)]*)\)\.each do \|file_name\|', recipe)]
        self.assertEqual(len(lists), 1, 'exactly one deployed remote_file allow-list')
        deployed = lists[0]
        self.assertEqual(len(deployed), len(set(deployed)))
        self.assertEqual(set(deployed), UPSTREAM_DEPLOY | {'scripts/brief.py', 'scripts/quota.py', 'scripts/agy.py', 'scripts/watch.py', 'scripts/retire-worker.sh', 'scripts/reconcile-scan.py', 'scripts/pr_gate.py', 'scripts/skill_triggers.py', 'scripts/item_store.py', 'scripts/lambda_handler.py', 'scripts/ledger_client.py', 'scripts/ledger_conservation.py', 'scripts/ledger_core.py', 'scripts/ledger_export.py', 'scripts/ledger_import.py', 'scripts/ledger_import_unknown.py', 'scripts/ledger_model.py', 'scripts/ledger_store.py', 'scripts/ledger_store.rb', 'scripts/sigv4.py', 'scripts/aws_creds.py', 'scripts/cosl', 'scripts/sqlite_store.py', 'scripts/remote_store.py', 'scripts/m9_suites.py', 'scripts/m9-suite-exemptions.json', 'scripts/tasks_impl.py', 'scripts/cos_site.py', 'scripts/procid.py'})
        self.assertFalse([name for name in deployed if name.startswith(('evals/', 'scripts/test_'))])
        self.assertEqual(recipe.count('remote_file '), 1)
        self.assertIn('mode "644"', recipe.split('remote_file ', 1)[1].split('end', 1)[0])
        resources = [name for name in __import__('re').findall(r'^ {0,2}([a-z_]+) "', recipe, __import__('re').M)
                     if name != 'mode']   # the site resources' own attributes sit at two spaces
        # file: the site files of ~/.config/deskstack (site.json, site.md, skills-site.md; plan-v2 3.1)
        self.assertEqual(sorted(set(resources)), ['agents_skill_link', 'directory', 'execute', 'file', 'remote_file'])
        self.assertEqual(resources.count('file'), 3)
        self.assertEqual(resources.count('execute'), 1)
        self.assertEqual(recipe.count('agents_skill_link "chief-of-staff"'), 1)
        for word in ('hooks/', 'settings.json', 'auth.json', 'credential', 'permission', 'codex-homes', '.gemini'):
            self.assertNotIn(word, recipe)
        distribution = (REPO / 'bin/test-claude-distribution').read_text()
        listed = distribution.split('expected_cos_files = %w[', 1)[1].split(']', 1)[0].split()
        self.assertEqual(sorted(listed), sorted(deployed))

    def test_ci_mutation_step_fails_when_either_runner_fails(self):
        workflow = (REPO / '.github/workflows/test-setup.yml').read_text()
        block = step_block(workflow, 'Chief of Staff placement gate mutations')
        body = []
        for line in block.split('run: |\n', 1)[1].splitlines():
            if line and not line.startswith(' ' * 8):
                break
            body.append(line[8:])
        with tempfile.TemporaryDirectory() as folder:
            script, stub = Path(folder) / 'step.sh', Path(folder) / 'python3'
            script.write_text('\n'.join(body) + '\n')
            stub.write_text('#!/bin/bash\ncase "$1" in\n*test_mutate_worker_placement.py) exit "$PLACEMENT" ;;\n'
                            '*test_mutate_quota_agy.py) exit "$QUOTA" ;;\nesac\nexit 9\n')
            stub.chmod(0o755)
            for placement, quota, expected in ((0, 0, 0), (1, 0, 1), (0, 1, 1)):
                env = dict(os.environ, PATH=folder + os.pathsep + os.environ['PATH'], TMPDIR=folder,
                           PLACEMENT=str(placement), QUOTA=str(quota))
                with self.subTest(placement=placement, quota=quota):
                    self.assertEqual(subprocess.run(['bash', '-e', str(script)], env=env).returncode, expected)

    def test_ci_runs_quota_agy_mutations_without_replacing_placement_suite(self):
        workflow = (REPO / '.github/workflows/test-setup.yml').read_text()
        step = step_block(workflow, 'Chief of Staff placement gate mutations')
        self.assertIn("PYTHONDONTWRITEBYTECODE: '1'", step)
        placement_line = ('python3 cookbooks/claude-code/files/skills/chief-of-staff/scripts/'
                          'test_mutate_worker_placement.py --output "$evidence/mutations"')
        quota_line = ('python3 cookbooks/claude-code/files/skills/chief-of-staff/scripts/'
                      'test_mutate_quota_agy.py --output "$evidence/quota-agy-mutations"')
        self.assertIn(placement_line, step)
        self.assertIn(quota_line, step)
        self.assertLess(step.index(placement_line), step.index(quota_line))
        self.assertIn('evidence=$(mktemp -d)', step)
        ledger = step_block(workflow, 'Chief of Staff task ledger regression suite')
        self.assertIn('cookbooks/claude-code/files/skills/chief-of-staff/scripts', ledger)
        self.assertIn('test_*.py', ledger)
        self.assertIn('unittest', ledger)
        for line in workflow.splitlines():
            if 'uses:' in line and not line.strip().startswith('#'):
                self.assertRegex(line, r'uses: [^@\s]+@[0-9a-f]{40}(\s|$)', line)
        job = workflow.split('\n  syntax-check:\n', 1)[1].split('\n  ', 1)[0] + workflow.split('\n  syntax-check:\n', 1)[1][:400]
        self.assertIn('permissions:\n      contents: read', job)

    def test_dispatch_cells_match_owner_and_f7fe2ec(self):
        import quota
        text = (SKILL / 'references/dispatch.md').read_text()
        rows = table_rows(text, '| Work type | Default harness | Claude | Codex | agy |')
        frozen = [[cell.strip() for cell in line.strip().strip('|').split(' | ')] for line in F7FE2EC_ROWS.splitlines()]
        self.assertEqual(len(rows), 11)
        self.assertEqual([row[:4] for row in rows], frozen)
        self.assertEqual({row[0]: row[4] for row in rows}, OWNER_AGY)
        self.assertIn('For a worker fix after a failed check or review, agy uses\n`gemini-4-hydrogen-high` / `high` regardless of the ordinary row.', text)
        for row in rows[1:]:
            stages = {'Implementation, ambiguous, multi-file or migration': ['plan', 'build', 'failed-check fix'],
                      'Research, many sources': ['readers', 'synthesis']}.get(row[0], [None])
            for stage in stages:
                cell = quota.agy_cell(row[0], stage=stage)
                # The cell's whole ordered alternatives list is one `;` segment of the table cell.
                listed = ', else '.join(item['model'] + ' / ' + item['effort']
                                        for item in cell.get('alternatives', [cell]))
                segments = row[4].split('; ')
                self.assertIn((stage + ' ' if stage else '') + listed, segments if stage else segments[:1])
                fixed = quota.agy_cell(row[0], stage=stage, failed_check=True)
                self.assertEqual((fixed['model'], fixed['effort']), ('gemini-4-hydrogen-high', 'high'))
                if row[0] == 'Checkable output (tests, verifier)':
                    cells = quota.work_row(row[0], base_models={'claude': 'opus', 'codex': 'gpt-6.1-sol'})['cells']
                else:
                    cells = quota.work_row(row[0], stage=stage, review_author='codex' if row[0] == 'Review, security' else None)['cells']
                    self.assertIn(cells['claude']['model'] + ' / ' + cells['claude']['effort'], row[2])
                    if cells['codex']:
                        self.assertIn(cells['codex']['model'] + ' / ' + cells['codex']['effort'], row[3])
                    else:
                        self.assertEqual(row[3], 'none')
                self.assertEqual(cells['agy']['model'], cell['model'])
        with self.assertRaises(ValueError):
            quota.agy_cell('CoS itself')
        with self.assertRaises(ValueError):
            quota.agy_cell('CoS itself', failed_check=True)


def deployed_new_examples():
    """Every `tasks.py new` command in a fenced block of a deployed Markdown file."""
    import re
    recipe = (COOKBOOK / 'chief-of-staff-skill.rb').read_text()
    deployed = re.findall(r'%w\(([^)]*)\)\.each do \|file_name\|', recipe)[0].split()
    found = []
    for name in deployed:
        if not name.endswith('.md'):
            continue
        text = (SKILL / name).read_text()
        for block in re.findall(r'```[a-z]*\n(.*?)```', text, re.S):
            joined = block.replace('\\\n', ' ')
            for line in joined.splitlines():
                match = re.search(r'tasks\.py"? new (.*)$|\$ledger"? new (.*)$', line)
                if match:
                    found.append((name, (match.group(1) or match.group(2)).strip()))
    return found


def expand_example(command):
    """Placeholders become inert fixture values; documented optional repeats are dropped."""
    import re
    import shlex
    command = re.sub(r'\[[^\]]*\.\.\.\]', '', command)
    command = re.sub(r'<([a-z_]+(?:\|[a-z_]+)+)>', lambda m: m.group(1).split('|')[0], command)
    command = re.sub(r'<[^>]+>', 'fixture-value', command)
    return ['new', *shlex.split(command)]


class DeployedExampleTest(unittest.TestCase):
    def test_all_deployed_new_examples_parse_explicit_contract(self):
        import contextlib
        import io
        examples = deployed_new_examples()
        sources = {name for name, _ in examples}
        self.assertIn('references/linear.md', sources)
        self.assertIn('references/ledger.md', sources)
        for name, command in examples:
            argv = expand_example(command)
            with self.subTest(source=name, command=command):
                try:
                    with contextlib.redirect_stderr(io.StringIO()):
                        args = tasks.parser().parse_args(argv)
                except SystemExit:
                    self.fail('deployed new example does not parse: ' + name + ': ' + command)
                self.assertIn(args.quota_policy, {'auto-v1', 'legacy'})
                self.assertTrue(str(args.owner_request_ref))
                self.assertTrue(args.action_id)
                self.assertIn(args.workspace_mode, {'repository_read', 'repository_write', 'no_repository'})
                if args.quota_policy == 'legacy':
                    self.assertTrue((args.legacy_reason or '').strip())
        # The parser itself refuses an example that omits any required contract option.
        base = expand_example(dict(examples)['references/linear.md'])
        for option in ('--quota-policy', '--owner-request-ref', '--action-id', '--workspace-mode'):
            if option not in base:
                continue  # already reported by the example assertions above
            index = base.index(option)
            with self.subTest(missing=option), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                tasks.parser().parse_args(base[:index] + base[index + 2:])


# Plan d2ee6e7745c449f4 section 5: the only files this build may change.
F_FILES = {
    'cookbooks/claude-code/files/skills/chief-of-staff/SKILL.md',
    'cookbooks/claude-code/files/skills/chief-of-staff/agents/openai.yaml',
    'cookbooks/claude-code/files/skills/chief-of-staff/references/dispatch.md',
    'cookbooks/claude-code/files/skills/chief-of-staff/references/hc-route.md',
    'cookbooks/claude-code/files/skills/chief-of-staff/references/supervision-handoff.md',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/tasks.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/quota.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/agy.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/board.rb',
    'cookbooks/claude-code/chief-of-staff-skill.rb',
    'bin/worker-profile',
    'bin/test-worker-profiles',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_quota.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_observe_agy.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_agy_dispatch.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_mutate_quota_agy.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_quota_board.py',
    'cookbooks/claude-code/files/hooks/test-cos-worker-wait-loop.sh',
    'docs/runbook/worker-instruction-profiles.md',
    'bin/test-claude-distribution',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/placement.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_worker_placement.py',
    '.github/workflows/test-setup.yml',
    'cookbooks/claude-code/worker-profiles.rb',
    'cookbooks/codex-cli/files/generate_config.sh',
    'bin/test-worker-profiles-recipe',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/takeover.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_tasks.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_takeover.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_checklist.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_envelopes.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_inbox.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_ledger_revisions.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_linear.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_observe.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_observe_herdr.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_pane_lifecycle.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/scripts/test_remote_dispatch.py',
    'cookbooks/claude-code/files/skills/chief-of-staff/references/linear.md',
    'cookbooks/claude-code/files/skills/chief-of-staff/evals/build-fixtures.sh',
    'cookbooks/claude-code/files/skills/chief-of-staff/evals/README.md',
}
# Each required receipt is read and judged from its own content; a caller flag is never proof.
SUITE_PASS = {
    'python-discovery': r'^Ran ([1-9][0-9]*) tests? in .*\n\nOK\b',
    'worker-profiles': r'^Ran ([1-9][0-9]*) tests? in .*\n\nOK\b',
    'worker-profiles-recipe': r'^Ran ([1-9][0-9]*) tests? in .*\n\nOK\b',
    'cloud-setup': r'^Ran ([1-9][0-9]*) tests? in .*\n\nOK\b',
    'claude-distribution': r'^Local resource declarations match the pre-split fixture',
    'wait-loop': r'^passed=([1-9][0-9]*) failed=0$',
    'worker-state-hook': r'^passed=([1-9][0-9]*) failed=0$',
    'stop-notify-hook': r'^passed=([1-9][0-9]*) failed=0$',
    'audit-cookbook-reachability': r'^OK: every cookbook is reachable or allowlisted\.$',
    'lint-cookbooks': r'^OK: no violations\.$',
}
DRY_RUNS = {'claude-code::chief-of-staff-skill': 'cookbooks/claude-code/chief-of-staff-skill.rb',
            'claude-code::worker-profiles': 'cookbooks/claude-code/worker-profiles.rb'}
# B10 / T10 live receiving-state receipts; a unit build cannot supply them.
LIVE_FIELDS = ('agy_fresh', 'agy_resume_same_uuid', 'agy_inbox', 'agy_observation', 'agy_check',
               'agy_retirement', 'codex_ready_hc_repository', 'codex_ready_hc_worktree',
               'codex_ready_herdr1_repository', 'codex_ready_herdr1_worktree',
               'codex_refusal_hc_task_directory', 'codex_refusal_herdr1_task_directory')


def registered(entry, criterion):
    """Rehash one registered evidence file; its bytes, not the manifest, are the evidence."""
    import re
    if not isinstance(entry, dict) or not re.fullmatch(r'[a-f0-9]{64}', str(entry.get('sha256') or '')):
        raise ValueError(criterion + ': evidence entry needs a path and sha256')
    path = Path(str(entry.get('log') or entry.get('results') or entry.get('receipt') or ''))
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError(criterion + ': evidence is not an absolute regular file: ' + str(path))
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry['sha256']:
        raise ValueError(criterion + ': evidence changed after registration: ' + str(path))
    return data.decode('utf-8', 'replace')


def changed_scope(source_root, baseline, upstream):
    """The build's own changes: commits since the upstream merge base plus the working tree."""
    def git(*args):
        return subprocess.run(['git', '-C', str(source_root), *args], check=True, capture_output=True,
                              text=True).stdout
    if subprocess.run(['git', '-C', str(source_root), 'merge-base', '--is-ancestor', baseline, 'HEAD'],
                      capture_output=True).returncode != 0:
        raise ValueError('B11: baseline is not an ancestor of the build head')
    base = git('merge-base', 'HEAD', upstream).strip() if upstream else baseline
    names = set()
    for args in (('diff', '--name-only', base, 'HEAD'), ('diff', '--name-only'), ('diff', '--name-only', '--cached'),
                 ('ls-files', '--others', '--exclude-standard')):
        names.update(line for line in git(*args).splitlines() if line)
    return names


def validate_build_evidence(manifest_path, source_root, baseline, stage, upstream=None):
    import re
    if stage not in {'unit', 'complete'}:
        raise ValueError('stage must be unit or complete')
    manifest = json.loads(Path(manifest_path).read_text())
    if not isinstance(manifest, dict) or manifest.get('schema') != 'build-receipt-v1':
        raise ValueError('B09: build receipt schema is not build-receipt-v1')
    outside = sorted(changed_scope(source_root, baseline, upstream) - F_FILES)
    if outside:
        raise ValueError('B11: files outside F01-F41 changed: ' + ', '.join(outside))
    suites = {item.get('name'): item for item in manifest.get('suites') or [] if isinstance(item, dict)}
    for name, pattern in SUITE_PASS.items():
        if name not in suites:
            raise ValueError('B09: required suite receipt is missing: ' + name)
        text = registered(suites[name], 'B09 ' + name)
        if not re.search(pattern, text, re.M) or re.search(r'^(FAILED|FAIL:|ERROR:)', text, re.M):
            raise ValueError('B09: suite receipt does not show a passing run: ' + name)
    mutations = {item.get('name'): item for item in manifest.get('mutations') or [] if isinstance(item, dict)}
    for name in ('placement', 'quota-agy'):
        if name not in mutations:
            raise ValueError('B09: required mutation receipt is missing: ' + name)
        rows = json.loads(registered(mutations[name], 'B09 ' + name))
        if (not isinstance(rows, list) or not rows
                or any(not isinstance(row, dict) or row.get('killed') is not True
                       or not isinstance(row.get('tests_run', 1), int) or row.get('tests_run', 1) < 1 for row in rows)):
            raise ValueError('B09: mutation receipt has a survivor, invalid or zero-test run: ' + name)
    dry = {item.get('cookbook'): item for item in manifest.get('dry_runs') or [] if isinstance(item, dict)}
    for cookbook, recipe in DRY_RUNS.items():
        if cookbook not in dry:
            raise ValueError('B09: mitamae dry-run receipt is missing: ' + cookbook)
        text = registered(dry[cookbook], 'B09 ' + cookbook)
        if (not text.startswith(' INFO : Starting mitamae...') or ('/' + recipe) not in text
                or re.search(r'^ ?ERROR ?:', text, re.M) or not text.rstrip().endswith('exit=0')):
            raise ValueError('B09: mitamae dry-run receipt does not show a clean run: ' + cookbook)
    result = {'stage': stage, 'scope': 'F01-F41', 'suites': sorted(suites), 'mutations': sorted(mutations),
              'dry_runs': sorted(dry)}
    if stage == 'unit':
        result['unverified'] = ['B10', 'B08 live', 'B13 live']
        return result
    live = manifest.get('live')
    if not isinstance(live, dict):
        raise ValueError('B10: live receiving-state receipts are missing')
    for field in LIVE_FIELDS:
        entry = live.get(field)
        text = registered(entry, 'B10 ' + field)
        try:
            receipt = json.loads(text)
        except ValueError:
            raise ValueError('B10: live receipt is not a native receiver record: ' + field) from None
        if (not isinstance(receipt, dict) or receipt.get('origin') != 'native-receiver'
                or receipt.get('fixture') is not False or not receipt.get('observed_at')
                or not isinstance(receipt.get('native'), dict) or not receipt['native']):
            raise ValueError('B10: live receipt is fixture, prose or not native receiving state: ' + field)
    fresh = json.loads(registered(live['agy_fresh'], 'B10 agy_fresh'))
    resumed = json.loads(registered(live['agy_resume_same_uuid'], 'B10 agy_resume_same_uuid'))
    if fresh['native'].get('session') != resumed['native'].get('session') or not fresh['native'].get('session'):
        raise ValueError('B10: resumed agy run does not reuse the fresh native session')
    result['unverified'] = []
    return result


class BuildEvidenceTest(unittest.TestCase):
    """D06: the validator judges receipts by their own bytes and the real git scope."""
    SUITE_TEXT = {
        'python-discovery': 'Ran 590 tests in 1078.300s\n\nOK\n', 'worker-profiles': 'Ran 23 tests in 9.1s\n\nOK\n',
        'worker-profiles-recipe': 'Ran 6 tests in 30.2s\n\nOK\n', 'cloud-setup': 'Ran 12 tests in 1.0s\n\nOK\n',
        'claude-distribution': 'Local resource declarations match the pre-split fixture (including every hook).\n',
        'wait-loop': 'passed=21 failed=0\n', 'worker-state-hook': 'passed=60 failed=0\n',
        'stop-notify-hook': 'passed=49 failed=0\n',
        'audit-cookbook-reachability': 'OK: every cookbook is reachable or allowlisted.\n',
        'lint-cookbooks': 'cookbook lint (242 recipes scanned)\nOK: no violations.\n'}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        def git(*args):
            subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Fixture', '-c', 'user.email=f@sample.example',
                            '-c', 'commit.gpgsign=false', *args], check=True, capture_output=True)
        self.git = git
        git('init', '-q')
        target = self.repo / 'cookbooks/claude-code/files/skills/chief-of-staff/scripts/quota.py'
        target.parent.mkdir(parents=True)
        target.write_text('baseline\n')
        git('add', '-A'); git('commit', '-qm', 'baseline')
        self.baseline = subprocess.run(['git', '-C', str(self.repo), 'rev-parse', 'HEAD'], check=True,
                                       capture_output=True, text=True).stdout.strip()
        target.write_text('changed\n')
        git('add', '-A'); git('commit', '-qm', 'build')
        self.evidence = self.root / 'evidence'
        self.evidence.mkdir()

    def entry(self, name, text, key='log'):
        self.count = getattr(self, 'count', 0) + 1
        path = self.evidence / ('%03d-%s.txt' % (self.count, name.replace(':', '-')))
        path.write_text(text)
        return {key: str(path), 'sha256': hashlib.sha256(text.encode()).hexdigest()}

    def manifest(self, **changes):
        doc = {'schema': 'build-receipt-v1',
               'suites': [dict(self.entry(name, text), name=name) for name, text in self.SUITE_TEXT.items()],
               'mutations': [dict(self.entry(name, json.dumps([{'name': 'm', 'killed': True, 'tests_run': 1}]),
                                             'results'), name=name) for name in ('placement', 'quota-agy')],
               'dry_runs': [dict(self.entry(cookbook, ' INFO : Starting mitamae...\n INFO :   Recipe: /build/' + recipe
                                            + '\n INFO : done\nexit=0\n'), cookbook=cookbook)
                            for cookbook, recipe in DRY_RUNS.items()]}
        doc.update(changes)
        path = self.root / 'build-receipt.json'
        path.write_text(json.dumps(doc))
        return path

    def validate(self, path, stage='unit'):
        return validate_build_evidence(path, self.repo, self.baseline, stage, upstream=None)

    def live(self, **override):
        receipts = {}
        for field in LIVE_FIELDS:
            # Explicitly synthetic: the shape a native receiver record must have; never T10 evidence.
            body = {'origin': 'native-receiver', 'fixture': False, 'observed_at': '2026-12-04T00:00:00Z',
                    'native': {'session': '63203c83-4313-414d-a39a-981ab955448c', 'field': field}}
            body.update(override.get(field, {}))
            receipts[field] = self.entry(field, json.dumps(body), 'receipt')
        return receipts

    def test_build_receipt_requires_scope_checks_and_live_receiver_fields(self):
        result = self.validate(self.manifest())
        self.assertEqual(result['stage'], 'unit')
        self.assertIn('B10', result['unverified'])
        with self.assertRaisesRegex(ValueError, 'B10'):
            self.validate(self.manifest(), 'complete')
        self.assertEqual(self.validate(self.manifest(live=self.live()), 'complete')['unverified'], [])
        for field, override in (('agy_fresh', {'fixture': True}), ('agy_inbox', {'origin': 'worker-report'}),
                                ('codex_ready_hc_worktree', {'native': {}}),
                                ('agy_resume_same_uuid', {'native': {'session': '00000000-0000-4000-8000-000000000000'}})):
            with self.subTest(live=field), self.assertRaisesRegex(ValueError, 'B10'):
                self.validate(self.manifest(live=self.live(**{field: override})), 'complete')
        prose = self.live()
        prose['agy_check'] = self.entry('prose', 'The worker said the check passed.', 'receipt')
        with self.assertRaisesRegex(ValueError, 'B10'):
            self.validate(self.manifest(live=prose), 'complete')
        missing = self.live()
        missing.pop('agy_retirement')
        with self.assertRaisesRegex(ValueError, 'B10'):
            self.validate(self.manifest(live=missing), 'complete')
        # Each unit criterion is read from its own receipt.
        doc = json.loads(self.manifest().read_text())
        cases = {
            'missing suite': dict(suites=doc['suites'][1:]),
            'failing suite': dict(suites=[dict(self.entry('python-discovery', 'Ran 590 tests in 1s\n\nFAILED (failures=1)\n'),
                                               name='python-discovery')] + doc['suites'][1:]),
            'caller boolean only': dict(suites=[{'name': 'python-discovery', 'passed': True}] + doc['suites'][1:]),
            'survivor': dict(mutations=[dict(self.entry('quota-agy', json.dumps([{'name': 'm', 'killed': False}]), 'results'),
                                            name='quota-agy'), doc['mutations'][0]]),
            'zero-test mutant': dict(mutations=[dict(self.entry('quota-agy', json.dumps([{'name': 'm', 'killed': True,
                                     'tests_run': 0}]), 'results'), name='quota-agy'), doc['mutations'][0]]),
            'dirty dry-run': dict(dry_runs=[dict(self.entry('dry', ' INFO : Starting mitamae...\n INFO :   Recipe: /build/'
                                                            'cookbooks/claude-code/chief-of-staff-skill.rb\nERROR : boom\nexit=1\n'),
                                                 cookbook='claude-code::chief-of-staff-skill'), doc['dry_runs'][1]]),
            'missing dry-run': dict(dry_runs=doc['dry_runs'][1:]),
        }
        for name, change in cases.items():
            with self.subTest(case=name), self.assertRaisesRegex(ValueError, 'B09'):
                self.validate(self.manifest(**change))
        path = self.manifest()
        log = Path(json.loads(path.read_text())['suites'][0]['log'])
        log.write_text(log.read_text() + 'appended later\n')
        with self.assertRaisesRegex(ValueError, 'changed after registration'):
            self.validate(path)
        # Scope comes from git itself: an out-of-inventory file (committed or not) is refused.
        (self.repo / 'README.md').write_text('out of scope\n')
        with self.assertRaisesRegex(ValueError, 'B11'):
            self.validate(self.manifest())
        (self.repo / 'README.md').unlink()
        self.validate(self.manifest())
        try:
            with self.assertRaisesRegex(ValueError, 'B11'):
                validate_build_evidence(self.manifest(), self.repo, 'f' * 40, 'unit', upstream=None)
        except subprocess.CalledProcessError as error:
            self.fail('a foreign baseline reached git diff instead of the ancestry refusal: ' + str(error))


# Plan F28-F38 (plus the F22 placement suite): fixtures migrated to the explicit contract.
MIGRATED_SUITES = ('test_tasks.py', 'test_takeover.py', 'test_checklist.py', 'test_envelopes.py', 'test_inbox.py',
                   'test_ledger_revisions.py', 'test_linear.py', 'test_observe.py', 'test_observe_herdr.py',
                   'test_pane_lifecycle.py', 'test_remote_dispatch.py', 'test_worker_placement.py')
# Gate verifiers a legacy fixture must not blanket-mock to make its old assertions pass.
POLICY_GATES = ('verify_quota_plan', 'verify_claude_plan', 'codex_trust_evidence', 'verify_workspace_binding',
                'verify_lineage_settled', 'verify_legacy_reroute', 'require_agy_contract', 'dispatch_gate')


class FixtureMigrationTest(unittest.TestCase):
    def test_explicit_policy_fixture_migration_keeps_old_assertions(self):
        import contextlib
        import io
        import re
        import test_quota
        argv = test_quota.legacy_new_args(Path(tempfile.mkdtemp(dir=os.environ.get('TMPDIR'))), 'controller')
        options = dict(zip(argv[::2], argv[1::2]))
        self.assertEqual(options['--quota-policy'], 'legacy')
        self.assertTrue(options['--legacy-reason'].strip())
        self.assertEqual(json.loads(Path(options['--owner-request-ref']).read_text())['schema'], 'owner-request-v1')
        self.assertEqual(options['--workspace-mode'], 'no_repository')
        self.assertTrue(options['--action-id'])
        for name in MIGRATED_SUITES:
            text = (SCRIPTS / name).read_text()
            with self.subTest(suite=name):
                self.assertNotRegex(text, r'@unittest\.skip|\.skipTest\(|@skip')
                self.assertGreater(len(re.findall(r'^    def test_', text, re.M)), 0)
                for gate in POLICY_GATES:
                    self.assertNotRegex(text, r"patch(?:\.object)?\([^)]*'" + gate + r"'[^)]*return_value=True",
                                        'blanket mock of ' + gate)
        # The historical remote observation target stays a real test in its suite.
        self.assertIn('def test_hc_remote_branch_and_exact_start_cwd(self', (SCRIPTS / 'test_tasks.py').read_text())
        # No wrapper auto-fills the contract: the real parser still refuses an omitted policy.
        base = ['new', '--owner', 'controller', '--topic', 't', '--cwd', '/tmp', '--scope', 's', '--acceptance', 'a',
                '--linear-waiver', 'w', *argv]
        index = base.index('--quota-policy')
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            tasks.parser().parse_args(base[:index] + base[index + 2:])

class MutationRunnerTest(unittest.TestCase):
    """B09/T7: the focused runner must reject survivors, import errors, zero-test and missing targets."""
    ANCHOR = "if len(matches) != 1:\n        raise ValueError('Codex rollout discovery did not find exactly one match')"
    TARGET = 'test_quota.CodexFrozenSessionTest.test_unique_rollout_and_double_match'

    def test_runner_rejects_surviving_import_zero_test_and_missing_target(self):
        import test_mutate_quota_agy as runner
        self.assertFalse(runner.killed(0, 3, 'OK'))
        self.assertFalse(runner.killed(1, 0, 'FAIL: x'))
        self.assertFalse(runner.killed(1, 2, 'FAIL: x\nERROR: y'))
        self.assertTrue(runner.killed(1, 1, 'FAIL: x'))
        rows = [('meta_kill', 'quota.py', self.ANCHOR,
                 "if not matches:\n        raise ValueError('Codex rollout discovery did not find exactly one match')", self.TARGET),
                ('meta_survive', 'quota.py', self.ANCHOR,
                 "if len(matches) != 1:  # inert\n        raise ValueError('Codex rollout discovery did not find exactly one match')", self.TARGET),
                ('meta_import_error', 'quota.py', self.ANCHOR, 'if (:', self.TARGET),
                ('meta_zero_tests', 'quota.py', self.ANCHOR,
                 "if not matches:\n        raise ValueError('Codex rollout discovery did not find exactly one match')", 'agy')]
        with tempfile.TemporaryDirectory() as directory:
            summary = runner.run(Path(directory) / 'out', rows, 2)
            results = {row['name']: row for row in json.loads((Path(directory) / 'out/results.json').read_text())}
        self.assertEqual(summary['killed'], 1)
        self.assertEqual(sorted(summary['survivors']), ['meta_import_error', 'meta_survive', 'meta_zero_tests'])
        self.assertTrue(results['meta_kill']['killed'])
        self.assertEqual(results['meta_zero_tests']['tests_run'], 0)
        self.assertNotEqual(results['meta_import_error']['exit_status'], 0)
        self.assertFalse(results['meta_import_error']['killed'])
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, 'baseline failed'):
            runner.run(Path(directory) / 'out', [('meta_missing', 'quota.py', self.ANCHOR, 'if True:',
                                                 'test_quota.CodexFrozenSessionTest.test_no_such_target')], 1)
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, 'anchor not unique'):
            runner.run(Path(directory) / 'out', [('meta_anchor', 'quota.py', 'return', 'return', self.TARGET)], 1)
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, 'must be unique'):
            runner.run(Path(directory) / 'out', [rows[0], rows[0]], 1)


# T5 (W01/W06): the documented watch and failure-path blocks, run against private fake receivers.
DISPATCH_DOC = Path(os.environ.get('COS_DISPATCH_DOC') or SKILL / 'references' / 'herdr1-route.md')
REFERENCES_DIR = DISPATCH_DOC.parent
FAKE_HERDR = r"""#!/usr/bin/env python3
import json, os, pathlib, sys, time
root = pathlib.Path(os.environ['WS'])
args = sys.argv[3:]
with (root/'calls').open('a') as out:
    out.write(json.dumps(args)+'\n')
status = (root/'status').read_text().strip()
if args[:2] == ['agent', 'get']:
    print(json.dumps({'result': {'agent': {'agent_status': status, 'agent': 'agy'}}}))
    sys.exit(0)
if args[:2] == ['agent', 'wait']:
    with (root/'waits').open('a') as out:
        out.write(args[args.index('--timeout')+1]+'\n')
    time.sleep(.12)
    print(json.dumps({'error': {'code': 'timeout'}}))
    sys.exit(1)
with (root/'terminal-input').open('a') as out:
    out.write(' '.join(args))
sys.exit(2)
"""
FAKE_TASKS = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ['WS'])
with (root/'calls').open('a') as out:
    out.write(json.dumps(sys.argv[1:2])+'\n')
scenario = (root/'scenario').read_text().strip()
if sys.argv[1] == 'policy-scan':
    if scenario == 'scan-fails':
        sys.exit(1)
    hold = {'state': 'active', 'source': 'native_policy'} if scenario == 'sidechain-rejection' else None
    status = {'sidechain-rejection': 'coverage_unverified', 'incomplete': 'coverage_pending',
              'outage': 'coverage_unverified', 'clear': 'coverage_clear',
              'released': 'covered_with_released_denials'}[scenario]
    print(json.dumps({'task': {'policy_hold': hold}, 'policy_coverage': {'status': status}}))
    sys.exit(0)
if sys.argv[1] == 'quota':
    print(json.dumps({'selection': {}}))
    sys.exit(0)
sys.exit(3)
"""


def documented_block(marker, doc='herdr1-route.md'):
    import re
    text = (REFERENCES_DIR / doc).read_text()
    blocks = [block for block in re.findall(r'```bash\n(.*?)```', text, re.S) if block.startswith(marker + '\n')]
    if len(blocks) != 1:
        raise AssertionError('documented block must be unique: ' + marker)
    return blocks[0]


def doc_section(heading, doc):
    text = (REFERENCES_DIR / doc).read_text()
    start = text.index(heading)
    end = text.find('\n#', start + len(heading))
    return ' '.join(text[start:None if end == -1 else end].split())


class DocumentedWatchTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(dir=os.environ.get('TMPDIR')))
        self.addCleanup(__import__('shutil').rmtree, self.directory, True)
        self.bin = self.directory / 'bin'
        self.bin.mkdir()
        for name, body in (('herdr', FAKE_HERDR),):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o700)
        self.skill = self.directory / 'skill'
        (self.skill / 'scripts').mkdir(parents=True)
        (self.skill / 'scripts' / 'tasks.py').write_text(FAKE_TASKS)
        self.count = 0

    def run_block(self, block, status='idle', scenario=None, before=None, during=None, reuse=None):
        import threading
        self.count += 1
        root = reuse or self.directory / ('ws%d' % self.count)
        root.mkdir(exist_ok=True)
        (root / 'status').write_text(status)
        if scenario:
            (root / 'scenario').write_text(scenario)
        if before:
            before(root)
        script = root / 'block.sh'
        script.write_text(block)
        env = dict(os.environ, WS=str(root), s='fixture', worker='agy-worker', envelope=str(root / 'envelope-1.json'),
                   skill=str(self.skill), task='0011223344556677', owner='controller',
                   selection=str(root / 'selection.json'), selection_sha256='0' * 64,
                   PATH=str(self.bin) + os.pathsep + os.environ['PATH'])
        timer = threading.Timer(.3, lambda: during(root)) if during else None
        process = subprocess.Popen(['bash', str(script)], env=env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if timer:
            timer.start()
        try:
            out, error = process.communicate(timeout=20)
        finally:
            if timer:
                timer.join()
        calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()] if (root / 'calls').exists() else []
        return out.strip(), error, calls, root

    def test_agy_envelope_inbox_blocked_wait_and_recovery(self):
        section = doc_section('### agy workers', 'agy.md')
        order = [section.index(step) for step in ('`launch-command', '`worker-open', '`bind', '`worker-start', '`observe')]
        self.assertEqual(order, sorted(order), 'documented agy start order')
        for guard in ('Never send the prompt again with `agent prompt` and never type into the pane',
                      'there is no `state-<n>.json` or `digest-<n>.json`',
                      'read the dialog with `agent read` and report it; never answer it',
                      'On `hc`, `launch-command` includes the controller `PATH`',
                      'On `hc`, read it with `hc read`',
                      'Reports arrive only through the inbox and the envelope',
                      'run `inbox-ack` and re-arm the watch', 'keeps the same conversation UUID in a new tab',
                      'never a fallback'):
            self.assertIn(guard, section)
        block = documented_block('# watch-route: herdr1', 'herdr1-route.md')
        self.assertIn('SECONDS+600', block)
        block = block.replace('SECONDS+600', 'SECONDS+3').replace('SECONDS+30', 'SECONDS+1')
        message = '1-1732345678901234567-0123456789abcdef.json'
        def envelope(root):
            (root / 'envelope-1.json').write_text('{}')
        def inbox(root):
            (root / 'inbox').mkdir(exist_ok=True)
            (root / 'inbox' / message).write_text('{}')
        cases = (('envelope while the worker is settled', dict(status='done', before=envelope), 'envelope'),
                 ('envelope arrives during an idle wait', dict(during=envelope), 'envelope'),
                 ('inbox report arrives', dict(during=inbox), 'inbox'),
                 ('native dialog', dict(status='blocked'), 'blocked'),
                 ('working worker reaches the bound', dict(status='working'), 'timeout'))
        for name, kwargs, reason in cases:
            with self.subTest(case=name):
                out, error, calls, root = self.run_block(block, **kwargs)
                self.assertEqual(out, 'reason=' + reason, error)
                self.assertFalse((root / 'terminal-input').exists(), 'the watch typed into the agy pane')
                self.assertTrue(all(call[:2] in (['agent', 'get'], ['agent', 'wait']) for call in calls), calls)
                waits = [int(v) for v in (root / 'waits').read_text().split()] if (root / 'waits').exists() else []
                self.assertTrue(all(value <= 15000 for value in waits), waits)
        out, _, _, root = self.run_block(block, before=inbox)
        self.assertEqual(out, 'reason=inbox')
        (root / 'inbox' / 'read').mkdir()
        (root / 'inbox' / message).rename(root / 'inbox' / 'read' / message)
        out, _, _, _ = self.run_block(block, status='working', reuse=root)
        self.assertEqual(out, 'reason=timeout', 'an acknowledged message must not wake the re-armed watch')
        out, _, _, _ = self.run_block(block, during=envelope, reuse=root)
        self.assertEqual(out, 'reason=envelope')

    def test_watch_scans_bound_main_and_sidechains_before_quota_fallback(self):
        section = doc_section('### Before any fallback', 'profiles.md')
        self.assertIn('including Claude sidechains, before any quota selection', section)
        self.assertIn('never returns clear coverage after it started', section)
        block = documented_block('# failure-path: scan-before-quota', 'profiles.md')
        cases = (('sidechain-only rejection holds the task', 'sidechain-rejection', 'report_policy_hold', [['policy-scan']]),
                 ('incomplete coverage stops technically', 'incomplete', 'technical_stop', [['policy-scan']]),
                 ('non-policy outage stops without a hold', 'outage', 'technical_stop', [['policy-scan']]),
                 ('a failed scan never reaches quota', 'scan-fails', 'technical_stop', [['policy-scan']]),
                 ('released denials with full coverage proceed', 'released', 'selection_registered', [['policy-scan'], ['quota']]),
                 ('clear coverage proceeds after the scan', 'clear', 'selection_registered', [['policy-scan'], ['quota']]))
        for name, scenario, expected, calls in cases:
            with self.subTest(case=name):
                out, error, seen, _ = self.run_block(block, scenario=scenario)
                self.assertEqual(out, 'next=' + expected, error)
                self.assertEqual(seen, calls)


class AgyWorktreeTrustTest(unittest.TestCase):
    def test_launch_argv_trusted_worktree_flag(self):
        wt = '/srv/owner/.local/share/cos-work/0123456789abcdef/worktree'
        with_trust = agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', 'turn',
                                     trusted_worktree=wt)
        self.assertIn('--settings', with_trust)
        idx = with_trust.index('--settings')
        self.assertEqual(with_trust[idx + 1], json.dumps({'trustedWorkspaces': [wt]}, separators=(',', ':')))
        without_trust = agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', 'turn',
                                        trusted_worktree=None)
        self.assertNotIn('--settings', without_trust)
        with self.assertRaises(ValueError):
            agy.launch_argv('agy', 'gemini-4-hydrogen-medium', 'medium', '/safe/log', 'turn',
                            trusted_worktree='relative/worktree')

    def test_launch_command_and_recipe_trust_only_verified_cos_worktree(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            home = base / 'home'
            managed = home / 'Projects'
            cos_work = base / 'cos-work'
            managed.mkdir(parents=True)
            cos_work.mkdir(parents=True)

            def init_repo(repo_dir):
                repo_dir.mkdir(parents=True)
                subprocess.run(['git', 'init', '-q'], cwd=repo_dir, check=True)
                subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo_dir, check=True)
                subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo_dir, check=True)
                (repo_dir / 'README.md').write_text('hi\n')
                subprocess.run(['git', 'add', 'README.md'], cwd=repo_dir, check=True)
                subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=repo_dir, check=True)

            main_repo = managed / 'sample'
            init_repo(main_repo)
            foreign_repo = home / 'foreign'
            init_repo(foreign_repo)

            task_id = '0123456789abcdef'
            verified_wt = cos_work / task_id / 'worktree'
            verified_wt.parent.mkdir(parents=True)
            subprocess.run(['git', '-C', str(main_repo), 'worktree', 'add', '-q', '-b', 'feat/test', str(verified_wt)],
                           check=True)

            stray_wt = home / 'stray-worktree'
            subprocess.run(['git', '-C', str(main_repo), 'worktree', 'add', '-q', '-b', 'feat/stray', str(stray_wt)],
                           check=True)

            foreign_wt = cos_work / 'fedcba9876543210' / 'worktree'
            foreign_wt.parent.mkdir(parents=True)
            subprocess.run(['git', '-C', str(foreign_repo), 'worktree', 'add', '-q', '-b', 'feat/foreign',
                            str(foreign_wt)], check=True)

            plain_dir = cos_work / '1111111111111111' / 'worktree'
            plain_dir.mkdir(parents=True)

            def run_launch(cwd_path):
                sub_root = base / ('ledger-' + cwd_path.name + '-' + cwd_path.parent.name)
                sub_root.mkdir(parents=True, exist_ok=True)
                root, task, plan, plan_file = AgyDispatchTest().frozen_agy(str(sub_root))
                task['cwd'] = str(cwd_path)
                plan['cwd'] = str(cwd_path)
                plan_file.write_text(json.dumps(plan))
                task['attempts'] = [{
                    'number': 1, 'nonce': '1234567890abcdef', 'agent': 'worker', 'kind': 'agy',
                    'route': 'herdr1', 'model': plan['model'], 'effort': plan['effort'], 'profile': 'dev',
                    'execution_context': {'execution_cwd': str(cwd_path)},
                    'default_launch_plan': plan,
                }]
                tasks.save_task(root, task)
                with patch.dict(os.environ, {'HOME': str(home), 'COS_WORK_ROOT': str(cos_work)}), \
                     patch.object(placement, 'verify_auto_dispatch', return_value=True, create=True):
                    launch = tasks.run(tasks.parser().parse_args(
                        ['launch-command', task['id'], '--owner', 'controller', '--prompt', 'hello']), root)
                    launch_file = Path(root) / task['id'] / 'launch.json'
                    launch_file.write_text(json.dumps(launch))
                    current = tasks.read_task(root, task['id'])
                    recipe = placement.launch_recipe(
                        root, current, current['attempts'][0],
                        SimpleNamespace(hc_session=None, launch_file=str(launch_file)))
                    return launch, recipe

            pos_launch, pos_recipe = run_launch(verified_wt)
            self.assertIn('--settings', pos_launch['argv'])
            idx = pos_launch['argv'].index('--settings')
            self.assertEqual(pos_launch['argv'][idx + 1],
                             json.dumps({'trustedWorkspaces': [str(verified_wt)]}, separators=(',', ':')))
            self.assertEqual(pos_recipe['argv'], pos_launch['argv'])

            for label, bad_cwd in (('main_checkout', main_repo),
                                   ('plain_dir', plain_dir),
                                   ('foreign_repo_worktree', foreign_wt),
                                   ('outside_cos_work', stray_wt)):
                with self.subTest(case=label):
                    neg_launch, neg_recipe = run_launch(bad_cwd)
                    self.assertNotIn('--settings', neg_launch['argv'])
                    self.assertNotIn('--add-dir', neg_launch['argv'])
                    self.assertEqual(neg_recipe['argv'], neg_launch['argv'])

            # Main-checkout guard even when work_root == Projects, and symlink/canonical-path guard.
            self.assertIsNone(placement.verified_cos_worktree(main_repo, owner_home=home, work_root=managed))
            wt_symlink = cos_work / 'symlink-wt'
            wt_symlink.symlink_to(verified_wt)
            self.assertIsNone(placement.verified_cos_worktree(wt_symlink, owner_home=home, work_root=cos_work))

            # H1: started=True uses recorded trust decision (in-flight without record, or worktree removed after start);
            # started=False re-verifies live.
            with patch.dict(os.environ, {'HOME': str(home), 'COS_WORK_ROOT': str(cos_work)}), \
                 patch.object(placement, 'verify_auto_dispatch', return_value=True, create=True):
                # Case A: in-flight attempt started before trust feature (no trusted_worktree record, no --settings).
                inflight_root = base / 'ledger-inflight'
                inflight_root.mkdir(parents=True)
                i_root, i_task, i_plan, i_plan_file = AgyDispatchTest().frozen_agy(str(inflight_root))
                i_task['cwd'] = str(verified_wt)
                i_plan['cwd'] = str(verified_wt)
                i_plan_file.write_text(json.dumps(i_plan))
                i_log = Path(i_root) / i_task['id'] / 'agy-cli-1.log'
                i_argv = agy.launch_argv(i_plan['argv'][0], i_plan['model'], i_plan['effort'], i_log, 'hello')
                i_launch = {'argv': i_argv, 'env_set': dict(i_plan['env_set']),
                            'env_unset': list(dict.fromkeys([*i_plan['env_unset'], *sorted(placement.CONTROLLER_ENV)])),
                            'cwd': str(verified_wt)}
                i_launch_file = Path(i_root) / i_task['id'] / 'launch.json'
                i_launch_file.write_text(json.dumps(i_launch))
                i_task['attempts'] = [{
                    'number': 1, 'nonce': '1234567890abcdef', 'agent': 'worker', 'kind': 'agy',
                    'route': 'herdr1', 'model': i_plan['model'], 'effort': i_plan['effort'], 'profile': 'dev',
                    'execution_context': {'execution_cwd': str(verified_wt)},
                    'default_launch_plan': i_plan,
                    'turn_launch_request': {'prompt': 'hello'},
                }]
                tasks.save_task(i_root, i_task)
                i_current = tasks.read_task(i_root, i_task['id'])
                self.assertEqual(
                    placement.launch_recipe(i_root, i_current, i_current['attempts'][0],
                                            SimpleNamespace(hc_session=None, launch_file=str(i_launch_file)),
                                            started=True)['argv'],
                    i_argv,
                )

                # Case B: started attempt whose worktree is later removed still passes started=True,
                # while started=False re-verifies live and rejects the missing worktree.
                rm_root = base / 'ledger-removed'
                rm_root.mkdir(parents=True)
                r_root, r_task, r_plan, r_plan_file = AgyDispatchTest().frozen_agy(str(rm_root))
                r_wt = cos_work / '2222222222222222' / 'worktree'
                r_wt.parent.mkdir(parents=True)
                subprocess.run(['git', '-C', str(main_repo), 'worktree', 'add', '-q', '-b', 'feat/rm', str(r_wt)],
                               check=True)
                r_task['cwd'] = str(r_wt)
                r_plan['cwd'] = str(r_wt)
                r_plan_file.write_text(json.dumps(r_plan))
                r_task['attempts'] = [{
                    'number': 1, 'nonce': '1234567890abcdef', 'agent': 'worker', 'kind': 'agy',
                    'route': 'herdr1', 'model': r_plan['model'], 'effort': r_plan['effort'], 'profile': 'dev',
                    'execution_context': {'execution_cwd': str(r_wt)},
                    'default_launch_plan': r_plan,
                }]
                tasks.save_task(r_root, r_task)
                r_launch = tasks.run(tasks.parser().parse_args(
                    ['launch-command', r_task['id'], '--owner', 'controller', '--prompt', 'hello']), r_root)
                r_launch_file = Path(r_root) / r_task['id'] / 'launch.json'
                r_launch_file.write_text(json.dumps(r_launch))
                subprocess.run(['git', '-C', str(main_repo), 'worktree', 'remove', '--force', str(r_wt)], check=True)
                r_current = tasks.read_task(r_root, r_task['id'])
                self.assertEqual(
                    placement.launch_recipe(r_root, r_current, r_current['attempts'][0],
                                            SimpleNamespace(hc_session=None, launch_file=str(r_launch_file)),
                                            started=True)['argv'],
                    r_launch['argv'],
                )
                with self.assertRaisesRegex(ValueError, 'differs from frozen'):
                    placement.launch_recipe(r_root, r_current, r_current['attempts'][0],
                                            SimpleNamespace(hc_session=None, launch_file=str(r_launch_file)),
                                            started=False)


if __name__ == '__main__':
    if '--validate-build-evidence' in sys.argv:
        import argparse
        cli = argparse.ArgumentParser(description='Validate a build evidence manifest (plan D06).')
        cli.add_argument('--validate-build-evidence', required=True, type=Path)
        cli.add_argument('--source-root', required=True, type=Path)
        cli.add_argument('--baseline', required=True)
        cli.add_argument('--upstream', default='origin/main')
        cli.add_argument('--stage', required=True, choices=('unit', 'complete'))
        options = cli.parse_args()
        try:
            print(json.dumps(validate_build_evidence(options.validate_build_evidence, options.source_root,
                                                     options.baseline, options.stage, options.upstream)))
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            print(json.dumps({'error': str(error)}))
            sys.exit(1)
    else:
        unittest.main()
