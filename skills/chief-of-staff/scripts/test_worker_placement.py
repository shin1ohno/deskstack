from test_quota import legacy_new_args, owned_native_copy, skills_gate_off
"""Observe allocation commands, native identities and the receiving topology."""
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys
import pickle
import shlex
import shutil
import signal
import re
import time
from types import SimpleNamespace
import unicodedata
import uuid
from unittest.mock import patch

import tasks
import procid

REAL_HELPER_RESOLVER=tasks.placement._helper_resolver
REAL_NATIVE=tasks.placement.native


def quiet_pane_run(kwargs):
    """What native() makes of herdr 0.9.1's `pane run`, which prints nothing when it succeeds."""
    return '' if kwargs.get('raw') else json.loads(b'')


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def _owned_native():
    """A user-owned copy of `sleep` used as the native executable of fixture workers.

    Native identity checks require an executable owned by the execution user; a
    CI interpreter is root-owned, so the interpreter itself cannot stand in.
    The directory is resolved so a symlinked temp root (/var -> /private/var) does
    not trip the O_NOFOLLOW path walks.
    """
    import atexit
    import shutil as _shutil
    directory = Path(tempfile.mkdtemp(prefix='native-')).resolve()
    target = directory / 'native-sleep'
    owned_native_copy(target)
    atexit.register(_shutil.rmtree, directory, True)
    return target.resolve()


NATIVE = _owned_native()


def owned_codex_copy(target):
    """Copy `bash` to target, for a plan that needs a native file named `codex`.

    A copy of `sleep` cannot take that name: on Ubuntu 26.04 it is uutils, which picks its program by
    the name of the file and exits at once under any other name. `inert_process` keeps this copy waiting.
    """
    shutil.copy(Path(shutil.which('bash')).resolve(), target)
    os.chmod(target, 0o700)
    if procid.darwin():   # as owned_native_copy: macOS kills a copied platform binary
        subprocess.run(['codesign', '--force', '--sign', '-', str(target)], check=True, capture_output=True)


# What a read of a reaped process raises: ESRCH from /proc on Linux, procid.Gone on macOS.
REAPED = 'Gone' if procid.darwin() else 'ProcessLookupError'
# procid's per-process macOS reads that stand for /proc/<pid>/<leaf>.
DARWIN_READERS = {'stat': ('_rusage', '_getsid', '_bsdinfo'), 'cmdline': ('_procargs',)}


@contextlib.contextmanager
def darwin_read_race(process, leaf, error=None):
    """macOS proc_read_race: reap `process` (or raise `error`) at procid's first read of it."""
    raced = []

    def racing(original):
        def read(pid, *args):
            if pid != process.pid or raced:
                return original(pid, *args)
            if error is not None:
                raced.append(type(error).__name__)
                raise (procid.Denied('injected') if isinstance(error, PermissionError)
                       else ValueError('injected: ' + str(error)))
            process.kill()
            process.wait()
            try:
                value = original(pid, *args)
            except ValueError as caught:
                raced.append(type(caught).__name__)
                raise
            raced.append('no-error')
            return value
        return read
    with contextlib.ExitStack() as stack:
        for name in DARWIN_READERS[leaf]:
            stack.enter_context(patch.object(procid, name, racing(getattr(procid, name))))
        yield raced


@contextlib.contextmanager
def proc_read_race(process, leaf, error=None):
    """Open /proc/<pid>/<leaf> for real, then reap `process` (or raise `error`) before the read.

    The yielded list records what the first patched read saw: the kernel's own
    error type after a real reap (ESRCH -> ProcessLookupError), 'no-error', or
    the injected error's type. On macOS the race is at procid's read instead.
    """
    if procid.darwin():
        with darwin_read_race(process, leaf, error) as raced:
            yield raced
        return
    target = Path('/proc') / str(process.pid) / leaf
    raced = []
    def racing(original, mode):
        def read(self, *args, **kwargs):
            if self != target or raced:
                return original(self, *args, **kwargs)
            with open(self, mode) as handle:
                if error is not None:
                    raced.append(type(error).__name__)
                    raise error
                process.kill()
                process.wait()
                try:
                    data = handle.read()
                except OSError as caught:
                    raced.append(type(caught).__name__)
                    raise
                raced.append('no-error')
                return data
        return read
    with patch.object(Path, 'read_text', racing(Path.read_text, 'r')), \
            patch.object(Path, 'read_bytes', racing(Path.read_bytes, 'rb')):
        yield raced



FLOOR_TOOLS = 'Bash,Read,Edit,Write,Skill,ToolSearch'


def deploy_worker_floor(home):
    """S1: the worker floor as default.rb deploys it, beside its setup source; returns the suffix."""
    floor = home / '.claude/worker-floor'
    source = home / 'Projects/setup/cookbooks/claude-code/files/worker-floor'
    for directory in (floor, source):
        directory.mkdir(parents=True, exist_ok=True)
        for name in ('impl.json', 'docs.json'):
            (directory / name).write_text('{"permissions": {"deny": []}}\n')
            (directory / name).chmod(0o644)
    return ['--settings', str(floor / 'impl.json'), '--tools', FLOOR_TOOLS]

class NativeWorld:
    """A receiver: creation changes topology/focus, never just an exit code."""
    def __init__(self, route='herdr1'):
        self.route = route
        self.owner = '/fixture/socket#w1:p1' if route == 'herdr1' else 'hc:fixture#t1'
        self.proof = dict(verified=True, owner=self.owner, socket='/fixture/socket',
                          pane_id='w1:p1', workspace_id='w1', tab_id='w1:t1',
                          session='fixture', server='fixture', terminal_id='t1')
        self.proof['method']='hc-foreground-ancestry' if route=='hc' else 'foreground-ancestry'
        self.calls = []
        self.next = 10
        self.core = 'fixture-core'
        self.conflicts = 0
        self.version = 4
        self.fail_after = None
        self.doc_timeout = False
        self.invalid_versions=[]
        self.invalid_names=[]
        self.focus = ('w1', 'w1:t1', 'w1:p1')
        self.input = '所有者の書きかけです'.encode()
        self.geometry = {'w1:p1': (0, 0, 120, 40, False)}
        self.spaces = [dict(workspace_id='w1', label='owner')]
        self.tabs = {'w1': [dict(tab_id='w1:t1')]}
        self.panes = [dict(workspace_id='w1', tab_id='w1:t1', pane_id='w1:p1',
                           terminal_id='controller', agent='codex', agent_status='working')]
        self.terminals = {'t1': self.terminal('t1', {}, status={'state': 'working'})}
        self.doc = dict(unknown={'order': [3, 1, 2]}, selection='owner', spaces=[dict(
            id='owner', name='Owner', folder='/owner', extension=42,
            tabs=[dict(id='owner-tab', name='Owner', root=dict(id='owner-tab', type='row',
                children=[dict(id='owner-pane', type='block', content=dict(terminal='t1'))]))])])

    def terminal(self, address, labels, **extra):
        return dict(address=address, created_ms=self.next, pid=self.next,
                    argv=['/bin/zsh'], cwd='/fixture', state='live', status=None,
                    reported=False, labels=labels, notify=False, parent='t1',
                    die_with_parent=False, foreground=dict(pid=self.next, argv=['/bin/zsh']), **extra) if not extra else {
                        **self.terminal(address, labels), **extra}

    def native(self, argv, env=None, raw=False, timeout=10):
        self.calls.append(copy.deepcopy(argv))
        if argv[-1] in {'resolve','verify'}:
            return copy.deepcopy(self.proof)
        if argv[0] == 'herdr':
            if argv[1:3] == ['machine', 'list']:
                return [dict(id='machine-id', session='remote', enabled=True)]
            args = argv[3:]
            if args == ['status', 'server']:
                return 'socket: /fixture/socket\n'
            if args == ['workspace', 'list']:
                return {'result': {'workspaces': [dict(copy.deepcopy(s),focused=s['workspace_id']==self.focus[0]) for s in self.spaces]}}
            if args[:2] == ['tab', 'list']:
                return {'result': {'tabs': copy.deepcopy(self.tabs[args[-1]])}}
            if args[:2] == ['pane', 'list']:
                return {'result': {'panes': [dict(copy.deepcopy(p),focused=p['pane_id']==self.focus[2]) for p in self.panes if p['workspace_id']==args[-1]]}}
            if args[:2] == ['pane', 'process-info']:
                pane = next(p for p in self.panes if p['pane_id'] == args[-1])
                shell = pane.get('shell', not pane.get('agent'))
                program = '/bin/zsh' if shell else (pane.get('agent') or 'vim')
                return {'result': {'process_info': dict(shell_pid=1,
                    foreground_processes=[dict(pid=1 if shell else pane.get('pid', 2), argv=[program], cwd='/fixture')])}}
            if args[:2] in (['workspace', 'create'], ['tab', 'create']):
                self.next += 1
                wid = 'w' + str(self.next) if args[0] == 'workspace' else args[args.index('--workspace')+1]
                tid, pid = wid+':t'+str(self.next), wid+':p'+str(self.next)
                if args[0] == 'workspace':
                    self.spaces.append(dict(workspace_id=wid, label=args[args.index('--label')+1]))
                    self.tabs[wid] = []
                # Herdr reports a tab's own label, or its number when nobody named it.
                label = args[args.index('--label')+1] if args[0] == 'tab' and '--label' in args else '1'
                self.tabs[wid].append(dict(tab_id=tid, label=label))
                pane = dict(workspace_id=wid, tab_id=tid, pane_id=pid,
                            terminal_id='term'+str(self.next), agent=None, agent_status='unknown')
                self.panes.append(pane)
                self.geometry[pid] = (0, 0, 120, 40, False)
                if '--no-focus' not in args:
                    self.focus = (wid, tid, pid)
                if self.fail_after == args[0]:
                    raise ValueError('native response lost after creation')
                result=dict(tab=dict(tab_id=tid),root_pane=copy.deepcopy(pane))
                if args[0]=='workspace':result['workspace']=dict(workspace_id=wid)
                return {'result':result}
            if args[:2] == ['pane', 'split']:
                self.geometry['w1:p1'] = (0, 0, 60, 40, False)
                self.next += 1
                pane=dict(workspace_id='w1',tab_id='w1:t1',pane_id='w1:p'+str(self.next),
                          terminal_id='term'+str(self.next),agent=None)
                self.panes.append(pane)
                return {'result':dict(tab=dict(tab_id='w1:t1'),root_pane=pane)}
            if args[:2] in (['workspace','close'],['tab','close'],['server','stop']):
                return {'result':{}}
            if args[:2] in (['pane','focus'],['workspace','select'],['tab','select']):
                found=next((p for p in self.panes if p['pane_id']==args[-1]),None)
                self.focus=(found['workspace_id'],found['tab_id'],found['pane_id']) if found else ('selected',args[-1],args[-1])
                return {'result':{}}
            if args[:2] in (['agent', 'get'], ['pane', 'get']):
                pane = next(p for p in self.panes if p['pane_id'] == args[-1] or p.get('name') == args[-1])
                return {'result': {'agent' if args[0] == 'agent' else 'pane': copy.deepcopy(pane)}}
        if argv[0] == 'hc':
            assert env['HC_SESSION'] == 'fixture'
            args = argv[1:]
            if args == ['server', 'status', '--json']:
                return dict(core=dict(id=self.core))
            if args[:2] == ['get', '--json']:
                return copy.deepcopy(self.terminals[args[2]])
            if args[:2] == ['ls', '--all']:
                fields=('address','agent','cwd','name','parent','state','status','turn')
                return dict(terminals=[{key:copy.deepcopy(item.get(key)) for key in fields}
                    for item in self.terminals.values()],machines=[],hidden_finished=0)
            if args[0] == 'run':
                self.next += 1
                labels = dict(args[i+1].split('=', 1) for i, v in enumerate(args) if v == '--label')
                address = 't'+str(self.next)
                terminal = self.terminal(address, labels,
                    name=args[args.index('--name')+1], cwd=args[args.index('--cwd')+1],
                    parent=args[args.index('--parent')+1], notify='--no-notify' not in args,
                    die_with_parent='--outlive-parent' not in args)
                if '--' in args:
                    terminal['argv'] = args[args.index('--')+1:]
                    terminal['foreground']['argv'] = terminal['argv']
                self.terminals[address] = terminal
                if terminal['notify']:
                    self.input += b'parent note'
                if self.fail_after == 'run':
                    raise ValueError('native response lost after creation')
                return {key:copy.deepcopy(terminal[key]) for key in ('address','name','cwd','state')}
        raise AssertionError('unsupported native command: '+repr(argv))

    def rpc(self, method, params):
        self.calls.append(['rpc', method, copy.deepcopy(params)])
        if method == 'hello':
            return dict(core=dict(id=self.core))
        if method == 'terminal.get':
            return copy.deepcopy(self.terminals[params['terminal']])
        if method == 'doc.get':
            return dict(version=self.version, value=copy.deepcopy(self.doc))
        if method == 'doc.set':
            import placement
            if self.conflicts:
                self.conflicts -= 1
                self.version += 1
                self.doc['concurrent'] = self.version
                raise placement.Conflict('conflict')
            if params['version']!=self.version:
                self.invalid_versions.append((params['version'],self.version))
                raise placement.Conflict('version conflict')
            if params['name']!='herdr-app':self.invalid_names.append(params['name'])
            self.doc = copy.deepcopy(params['value'])
            self.version += 1
            if self.doc_timeout:
                self.doc_timeout = False
                raise TimeoutError('set response lost')
            return dict(version=self.version)
        raise AssertionError('unsupported RPC: '+method)


class PlacementTest(unittest.TestCase):
    def test_codex_quota_plan_catalog_bound_is_four_mib_and_hash_checked(self):
        # TC18 (a): the saved Codex catalog may pass 1 MiB (a real models_cache.json
        # does) but not 4 MiB, and its sha256 must still match the prepared plan.
        import placement
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / 'home'
            root = Path(tmp) / 'state'
            task_id = '0123456789abcdef'
            cwd = home / 'work'
            task = {'id': task_id, 'owner': 'hc:default#t1', 'cwd': str(cwd), 'source_cwd': str(cwd),
                    'workspace_mode': 'repository_read', 'origin': {'receipt_sha256': 'a' * 64}}
            profile_home = home / '.agents/codex-homes/common'
            profile_home.mkdir(parents=True)
            setup = home / 'Projects/setup'
            source = setup / 'cookbooks/claude-code/files/instructions/generated'
            source.mkdir(parents=True)
            (source / 'common.codex.md').write_bytes(b'common profile\n')
            (profile_home / 'AGENTS.md').write_bytes(b'common profile\n')
            task_dir = root / task_id
            task_dir.mkdir(parents=True)
            installed = {'native_executable': str(home / 'bin/codex'), 'native_executable_stat': {'ino': 1}}
            trust = {'common_dir': str(cwd / '.git')}
            repository = {'common_dir': str(cwd / '.git'), 'root': str(setup), 'main_root': str(setup)}

            def catalog(name, size):
                document = {'models': [{'slug': 'm', 'supported_reasoning_levels': [{'effort': 'high'}]}],
                            'pad': ''}
                document['pad'] = 'x' * (size - len(json.dumps(document)))
                path = task_dir / name
                path.write_text(json.dumps(document))
                self.assertEqual(path.stat().st_size, size)
                return path

            def plan(path, digest=None):
                return {'task_id': task_id, 'owner_epoch': placement.owner_epoch(task),
                        'origin_receipt_sha256': 'a' * 64, 'harness': 'codex', 'route': 'hc',
                        'launch_ready': True, 'cwd': str(cwd), 'profile': 'common', 'model': 'm',
                        'effort': 'high', 'profile_file': str(profile_home / 'AGENTS.md'),
                        'codex_home': str(profile_home), 'env_set': {'CODEX_HOME': str(profile_home)},
                        'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL', 'OPENAI_API_KEY', 'CODEX_API_KEY'],
                        'argv': ['codex', '--no-daemon', '-C', str(cwd), '-m', 'm',
                                 '-c', 'model_reasoning_effort="high"', '-c', 'project_doc_max_bytes=0'],
                        'codex_trust': trust, 'source_root': str(source),
                        'instruction_bytes': len(b'common profile\n'),
                        'instruction_sha256': hashlib.sha256(b'common profile\n').hexdigest(),
                        'catalog_path': str(path),
                        'catalog_sha256': digest or hashlib.sha256(path.read_bytes()).hexdigest(),
                        'native_executable': installed['native_executable'], 'installed_codex': installed,
                        'native_executable_stat': installed['native_executable_stat']}

            with patch.object(Path, 'home', return_value=home), \
                    patch.object(placement, 'codex_repository', return_value=repository), \
                    patch.object(placement, 'codex_trust_evidence', return_value=trust), \
                    patch.object(placement, 'inspect_installed_codex', return_value=installed):
                def verdict(path, digest=None):
                    try:
                        return placement.verify_quota_plan(root, task, plan(path, digest), 'b' * 64)
                    except ValueError as error:
                        return 'refused: ' + str(error).split(':')[0]

                self.assertIs(verdict(catalog('small.json', 4096)), True)
                over_one = catalog('over-1mib.json', 1024 * 1024 + 4096)
                self.assertIs(verdict(over_one), True, 'a catalog over 1 MiB and within 4 MiB is accepted')
                self.assertIs(verdict(catalog('at-4mib.json', 4 * 1024 * 1024)), True)
                self.assertEqual(verdict(catalog('over-4mib.json', 4 * 1024 * 1024 + 1)),
                                 'refused: record exceeds size limit')
                self.assertIs(verdict(over_one, 'c' * 64), False,
                              'a catalog whose sha256 differs from the plan is refused')

    def test_claude_fresh_uuid_cannot_be_reused_and_unbound_resume_is_refused(self):
        self.world()
        task_id = self.auto_claude_task()
        task = tasks.read_task(self.root, task_id)
        previous = task['attempts'][-1]
        plan = previous['launch_plan']
        with self.assertRaisesRegex(ValueError, 'already used'):
            tasks.validate_claude_session_reservation(self.root, task, plan, False, None)
        with self.assertRaisesRegex(ValueError, 'earlier verified'):
            tasks.validate_claude_session_reservation(self.root, task, plan, True, previous)

    def test_claude_resume_argv_uses_only_the_previously_bound_uuid(self):
        import placement
        session = str(uuid.uuid4())
        plan = {'argv': ['claude', '--session-id', session, '--model', 'opus']}
        fresh = placement.prepared_worker_argv(plan, {'kind': 'claude'})
        self.assertEqual(fresh, plan['argv'])
        named_fresh = placement.prepared_worker_argv(plan, {'kind': 'claude', 'agent': 'cos-0123456789abcdef-1'})
        self.assertEqual(named_fresh, ['claude', '--name', 'cos-0123456789abcdef-1', '--session-id', session, '--model', 'opus'])
        resumed = placement.prepared_worker_argv(plan, {'kind': 'claude', 'reuse': True,
                                                        'resume_session': session})
        self.assertEqual(resumed, ['claude', '--resume', session, '--model', 'opus'])
        named_resumed = placement.prepared_worker_argv(plan, {'kind': 'claude', 'agent': 'cos-0123456789abcdef-1',
                                                              'reuse': True, 'resume_session': session})
        self.assertEqual(named_resumed, ['claude', '--resume', session, '--name', 'cos-0123456789abcdef-1', '--model', 'opus'])
        with self.assertRaisesRegex(ValueError, 'does not match'):
            placement.prepared_worker_argv(plan, {'kind': 'claude', 'reuse': True,
                                                  'resume_session': str(uuid.uuid4())})
        with self.assertRaisesRegex(ValueError, 'already sets --name'):
            placement.prepared_worker_argv({'argv': ['claude', '--name', 'old', '--model', 'opus']},
                                           {'kind': 'claude', 'agent': 'cos-0123456789abcdef-1'})

    def test_claude_launch_command_adds_name_on_fresh_and_resume(self):
        import placement
        import types
        self.world('hc')
        task_id = self.auto_claude_task(route='hc')
        first_attempt = tasks.read_task(self.root, task_id)['attempts'][-1]
        agent = first_attempt['agent']
        session = first_attempt['launch_plan']['native_session_id']
        fresh = tasks.run(tasks.parser().parse_args(['launch-command', task_id, '--owner', self.owner,
                                                     '--prompt', 'initial brief']), self.root)
        self.assertEqual(fresh['argv'][:3], ['claude', '--name', agent])
        self.assertIn('--session-id', fresh['argv'])
        # Simulate a settled session and resumed attempt; launch-command must emit --resume <id> --name <agent>.
        record = tasks.read_task(self.root, task_id)
        record['quota_policy'] = 'legacy'
        second = copy.deepcopy(record['attempts'][-1])
        second.update(number=2, reuse=True, resume_session=session)
        second.pop('original_launch_request', None)
        second.pop('turn_launch_request', None)
        record['attempts'].append(second)
        tasks.save_task(self.root, record)
        resumed = tasks.run(tasks.parser().parse_args(['launch-command', task_id, '--owner', self.owner,
                                                       '--prompt', 'follow-up brief']), self.root)
        self.assertEqual(resumed['argv'][:5], ['claude', '--resume', session, '--name', agent])
        self.assertNotIn('--session-id', resumed['argv'])
        # launch_recipe must accept the resumed launch file with --resume <id> --name <agent>.
        launch_file = self.root / task_id / 'resume-launch.json'
        launch_file.write_text(json.dumps(resumed))
        saved = tasks.read_task(self.root, task_id)
        recipe = placement.launch_recipe(self.root, saved, saved['attempts'][-1],
                                         types.SimpleNamespace(launch_file=str(launch_file), hc_session='fixture'))
        self.assertEqual(recipe['argv'][:5], ['claude', '--resume', session, '--name', agent])

    def test_codex_frozen_prompt_carries_brief_and_exact_nonce_line(self):
        ident = uuid.uuid4().hex[:16]
        attempt = {'number': 1, 'nonce': '0123456789abcdef'}
        directory = self.root / ident
        directory.mkdir()
        brief = directory / 'brief-1.md'
        brief.write_text('synthetic brief')
        task = {'id': ident}
        prompt = 'Read ' + str(brief)
        frozen = tasks.managed_codex_prompt(self.root, task, attempt, prompt)
        self.assertEqual(frozen, prompt + ' | Attempt nonce: 0123456789abcdef')
        self.assertEqual(tasks.managed_codex_prompt(self.root, task, attempt, frozen), frozen)
        for name, repeated in {'twice': frozen + ' | Attempt nonce: 0123456789abcdef',
                               'not at the end': frozen + ' and more'}.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'repeats'):
                tasks.managed_codex_prompt(self.root, task, attempt, repeated)
        with self.assertRaisesRegex(ValueError, 'brief'):
            tasks.managed_codex_prompt(self.root, task, attempt, 'unrelated')
        with self.assertRaisesRegex(ValueError, 'earlier verified'):
            tasks.validate_codex_resume_reservation(self.root, task, {'observed_session': str(uuid.uuid4())})

    def test_codex_managed_prompt_has_no_control_chars_for_herdr(self):
        """herdr refuses an agent argument that holds any control character (Unicode category Cc)."""
        import quota
        ident, nonce = uuid.uuid4().hex[:16], '0123456789abcdef'
        directory = self.root / ident
        directory.mkdir()
        brief = directory / 'brief-1.md'
        brief.write_text('synthetic brief')
        task, attempt = {'id': ident}, {'number': 1, 'nonce': nonce}
        prompt = 'Read ' + str(brief) + ' と実行'
        frozen = tasks.managed_codex_prompt(self.root, task, attempt, prompt)
        self.assertEqual([char for char in frozen if unicodedata.category(char) == 'Cc'], [])
        for char in '\n', '\r', '\t', '\0', '\x1b', '\x7f', '\x85':
            with self.subTest(repr(char)), self.assertRaisesRegex(ValueError, 'control character'):
                tasks.managed_codex_prompt(self.root, task, attempt, prompt + char + 'more')
        # The rollout of either form still proves its session: the new line, and the two lines frozen before it.
        for name, sent in {'one line': frozen, 'legacy lines': prompt + '\nAttempt nonce: ' + nonce}.items():
            with self.subTest(name):
                home = directory / name.replace(' ', '-')
                session = str(uuid.uuid4())
                rollout = home / 'sessions' / ('rollout-2026-01-01T00-00-00-' + session + '.jsonl')
                rollout.parent.mkdir(parents=True)
                now = datetime.now(timezone.utc)
                turn = {'type': 'event_msg', 'timestamp': (now + timedelta(seconds=1)).isoformat(), 'payload': {
                    'type': 'item_completed', 'item': {'type': 'UserMessage', 'content': [
                        {'type': 'input_text', 'text': sent}]}}}
                rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': session, 'cwd': '/work'}})
                                   + '\n' + json.dumps(turn) + '\n')
                try:
                    bound = quota.codex_session_identity(home, '/work', sent, nonce,
                        (now - timedelta(seconds=5)).isoformat(), (now + timedelta(seconds=5)).isoformat())
                    resumed = quota.codex_resume_identity(bound, '/work', sent, sent, nonce, now.isoformat())
                except ValueError as error:
                    self.fail('a rollout that carries its nonce was refused: ' + str(error))
                self.assertEqual([bound['session'], resumed['session']], [session, session])

    def test_attribution_finds_detached_cmdline_and_ppid_descendants(self):
        import placement
        directory = self.root / 'synthetic-attribution-target'
        nonce = 'attest-' + os.urandom(12).hex()
        parent_start = procid.start_identity(os.getpid())
        def child(argument):
            process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', argument],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
            self.addCleanup(process.wait)
            self.addCleanup(process.terminate)
            return process
        by_path = child(str(directory))
        by_nonce = child(nonce)
        by_parent = child('unrelated-argument')
        independent = placement.attributed_process_scan(directory, nonce, 2147483647, '1')
        self.assertIn(by_path.pid, independent['attributed_live_pids'])
        self.assertIn(by_nonce.pid, independent['attributed_live_pids'])
        self.assertNotIn(by_parent.pid, independent['attributed_live_pids'])
        descendant = placement.attributed_process_scan('/no-such-fixture-directory', 'nonce-not-present', os.getpid(), parent_start)
        self.assertIn(by_parent.pid, descendant['attributed_live_pids'])
        wrong_start = placement.attributed_process_scan('/no-such-fixture-directory', 'nonce-not-present', os.getpid(), '1')
        self.assertNotIn(by_parent.pid, wrong_start['attributed_live_pids'])

    def inert_child(self, *argv, new_session=True):
        process = subprocess.Popen([str(NATIVE), '60', *argv], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=new_session)
        self.addCleanup(process.wait)
        self.addCleanup(process.terminate)
        return process

    def test_process_inventory_skips_a_process_reaped_between_open_and_read(self):
        import placement
        child = self.inert_child()
        self.assertFalse(placement.process_group_is_empty(child.pid, child.pid))
        with proc_read_race(child, 'stat') as raced:
            try:
                empty = placement.process_group_is_empty(child.pid, child.pid)
            except ValueError as error:
                self.fail('an entry reaped between open and read was not skipped: ' + str(error))
        self.assertEqual(raced, [REAPED])
        self.assertTrue(empty)

    def test_process_inventory_still_fails_closed_on_other_read_errors(self):
        import placement
        child = self.inert_child()
        for error in (PermissionError(13, 'injected'), OSError(5, 'injected')):
            with proc_read_race(child, 'stat', error) as raced:
                with self.assertRaisesRegex(ValueError, 'inventory is incomplete'):
                    placement.process_group_is_empty(child.pid, child.pid)
            self.assertEqual(raced, [type(error).__name__])
        self.assertIsNone(child.poll())

    def darwin_snapshot_of(self, *pids):
        """Limit procid's KERN_PROC_ALL snapshot to pids and this process's ancestors (its positive control)."""
        snapshot = procid._snapshot

        def read():
            full = snapshot()
            keep, pid = {os.getpid(), *pids}, full[os.getpid()].ppid
            while pid > 1 and pid in full and pid not in keep:
                keep.add(pid)
                pid = full[pid].ppid
            return {pid: entry for pid, entry in full.items() if pid in keep}
        return patch.object(procid, '_snapshot', read)

    def darwin_scan(self, worker, start):
        import placement
        return placement.attributed_process_scan('/no-such-fixture-directory', 'nonce-not-present', worker, start)

    def darwin_attribution_scan_counts_a_reaped_process_as_vanished(self):
        # macOS takes state and parent from the snapshot; its per-process reads are argv and the worker's start.
        own = procid.start_identity(os.getpid())
        child = self.inert_child()
        with self.darwin_snapshot_of(child.pid):
            before = self.darwin_scan(os.getpid(), own)
            self.assertIn(child.pid, before['attributed_live_pids'])
            with proc_read_race(child, 'cmdline') as raced:
                result = self.darwin_scan(os.getpid(), own)
        # KERN_PROCARGS2 of a reaped process gives EINVAL; the rusage recheck then finds it gone.
        self.assertEqual(raced, ['ValueError'])
        self.assertEqual(result['attributed_live_pids'], [])
        self.assertEqual(result['counts'], dict(before['counts'], cmdline_readable=before['counts']['cmdline_readable'] - 1,
                                                vanished=before['counts']['vanished'] + 1))
        child = self.inert_child()
        start = procid.start_identity(child.pid)
        with self.darwin_snapshot_of(child.pid):
            before = self.darwin_scan(child.pid, start)
            with proc_read_race(child, 'stat') as raced:
                result = self.darwin_scan(child.pid, start)
        self.assertEqual(raced, ['Gone'])
        self.assertEqual(result['counts'], dict(before['counts'], vanished=before['counts']['vanished'] + 1))

    def darwin_attribution_scan_refuses_other_read_errors(self):
        # A same-uid process macOS cannot read makes the inventory incomplete, where Linux counts it unreadable.
        own = procid.start_identity(os.getpid())
        child = self.inert_child()
        start = procid.start_identity(child.pid)
        with self.darwin_snapshot_of(child.pid):
            with proc_read_race(child, 'cmdline', PermissionError(13, 'injected')) as raced:
                with self.assertRaisesRegex(ValueError, 'process inventory incomplete'):
                    self.darwin_scan(os.getpid(), own)
            self.assertEqual(raced, ['PermissionError'])
            with proc_read_race(child, 'stat', OSError(5, 'injected')) as raced:
                with self.assertRaisesRegex(ValueError, 'injected'):
                    self.darwin_scan(child.pid, start)
            self.assertEqual(raced, ['OSError'])
        self.assertIsNone(child.poll())

    def test_attribution_scan_counts_a_process_reaped_between_open_and_read_as_vanished(self):
        import placement
        if procid.darwin():
            self.darwin_attribution_scan_counts_a_reaped_process_as_vanished()
            return
        parent_start = procid.start_identity(os.getpid())
        listdir = os.listdir
        def scan(child):
            only = [str(os.getpid()), str(child.pid)]
            with patch.object(placement.os, 'listdir', lambda path: only if path == '/proc' else listdir(path)):
                return placement.attributed_process_scan('/no-such-fixture-directory', 'nonce-not-present',
                                                         os.getpid(), parent_start)
        child = self.inert_child()
        with proc_read_race(child, 'stat') as raced:
            result = scan(child)
        self.assertEqual(raced, ['ProcessLookupError'])
        self.assertEqual(result['counts'], {'seen': 2, 'stat_readable': 1, 'cmdline_readable': 1,
                                            'unreadable': 0, 'vanished': 1})
        child = self.inert_child()
        with proc_read_race(child, 'cmdline') as raced:
            result = scan(child)
        self.assertEqual(raced, ['ProcessLookupError'])
        self.assertEqual(result['attributed_live_pids'], [])
        self.assertEqual(result['counts'], {'seen': 2, 'stat_readable': 2, 'cmdline_readable': 1,
                                            'unreadable': 0, 'vanished': 1})

    def test_attribution_scan_keeps_other_read_errors_unreadable(self):
        import placement
        if procid.darwin():
            self.darwin_attribution_scan_refuses_other_read_errors()
            return
        parent_start = procid.start_identity(os.getpid())
        listdir = os.listdir
        child = self.inert_child()
        only = [str(os.getpid()), str(child.pid)]
        def scan():
            with patch.object(placement.os, 'listdir', lambda path: only if path == '/proc' else listdir(path)):
                return placement.attributed_process_scan('/no-such-fixture-directory', 'nonce-not-present',
                                                         os.getpid(), parent_start)
        with proc_read_race(child, 'cmdline', PermissionError(13, 'injected')) as raced:
            result = scan()
        self.assertEqual(raced, ['PermissionError'])
        self.assertEqual(result['attributed_live_pids'], [child.pid])
        self.assertEqual(result['counts'], {'seen': 2, 'stat_readable': 2, 'cmdline_readable': 1,
                                            'unreadable': 1, 'vanished': 0})
        with proc_read_race(child, 'stat', OSError(5, 'injected')) as raced:
            result = scan()
        self.assertEqual(raced, ['OSError'])
        self.assertEqual(result['counts'], {'seen': 2, 'stat_readable': 1, 'cmdline_readable': 1,
                                            'unreadable': 1, 'vanished': 0})
        self.assertIsNone(child.poll())

    def test_ambiguous_native_start_never_retries_or_falls_back(self):
        import placement
        world = self.world('herdr1')
        task = self.auto_claude_task()
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        shell = subprocess.Popen(['/bin/sh', '-c', 'read value'], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(shell.stdin.close)
        self.addCleanup(shell.wait)
        self.addCleanup(shell.terminate)
        original = world.native
        def native(argv, **kwargs):
            args = argv[3:] if argv and argv[0] == 'herdr' else []
            if args[:2] == ['pane', 'run']:
                world.calls.append(copy.deepcopy(argv))
                return quiet_pane_run(kwargs)
            if args[:2] == ['pane', 'read']:
                world.calls.append(copy.deepcopy(argv))
                return '$ '
            if args[:2] == ['agent', 'start']:
                world.calls.append(copy.deepcopy(argv))
                raise TimeoutError('fixture response lost after dispatch')
            result = original(argv, **kwargs)
            if 'process-info' in argv and len(world.panes) >= 3 and argv[-1] == world.panes[-1]['pane_id']:
                result['result']['process_info'] = {'shell_pid': shell.pid, 'foreground_processes': [
                    {'pid': shell.pid, 'argv': ['/bin/sh', '-c', 'read value']}]}
            return result
        with patch.object(placement, 'native', native):
            opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                '--herdr-session', 'fixture', '--launch-file', str(launch_file)]), self.root)['placement']
            tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
                '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), self.root)
            command = tasks.parser().parse_args(['worker-start', task, '--owner', self.owner])
            with self.assertRaises(TimeoutError):
                tasks.run(command, self.root)
            saved = tasks.read_task(self.root, task)
            self.assertIs(saved['attempts'][-1].get('start_unknown'), True)
            self.assertNotIn('quota_selection', saved)
            self.assertFalse(tasks.lineage_zero_execution(self.root, saved)['no_prior_execution'])
            with self.assertRaises(ValueError):
                tasks.run(command, self.root)
            self.assertEqual(len([call for call in world.calls if call[3:5] == ['agent', 'start']]), 1)

    def test_auto_worker_start_journals_intent_and_reads_native_process(self):
        import placement
        world = self.world('herdr1')
        task = self.auto_claude_task()
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        shell = subprocess.Popen(['/bin/sh', '-c', 'read value'], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(shell.stdin.close)
        self.addCleanup(shell.wait)
        self.addCleanup(shell.terminate)
        worker = {'process': None, 'inject_hold': False, 'wrong_argv': False, 'wrong_pid': False,
                  'screen': 'Rate limit reached; try again later.\n'}
        current_attempt = tasks.read_task(self.root, task)['attempts'][-1]
        expected = ['claude', '--name', current_attempt['agent'], '--model', 'opus', '--effort', 'high',
                    '--append-system-prompt-file', str(self.home / '.agents/profiles/dev.claude.md'),
                    '--session-id', current_attempt['launch_plan']['native_session_id'], 'fixture prompt',
                    *current_attempt['launch_options']]
        expected_name = [None]
        original = world.native
        def native(argv, **kwargs):
            args = argv[3:] if argv and argv[0] == 'herdr' else []
            if args[:2] == ['pane', 'run']:
                world.calls.append(copy.deepcopy(argv))
                self.assertTrue(args[-1].startswith('unset '))
                return quiet_pane_run(kwargs)
            if args[:2] == ['pane', 'read']:
                world.calls.append(copy.deepcopy(argv))
                if worker['inject_hold']:
                    changed = tasks.read_task(self.root, task)
                    changed['policy_hold'] = {'state': 'active', 'source': 'exclusion_violation', 'harness': 'claude'}
                    tasks.save_task(self.root, changed)
                    worker['inject_hold'] = False
                return '$ '
            if args[:2] == ['agent', 'read']:
                world.calls.append(copy.deepcopy(argv))
                self.assertEqual(args[2], expected_name[0])
                return worker['screen']
            if args[:2] == ['agent', 'start']:
                world.calls.append(copy.deepcopy(argv))
                self.assertEqual(args[args.index('--') + 1:], expected[1:])
                time.sleep(.03)
                child = subprocess.Popen([str(NATIVE), '60'],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
                self.addCleanup(child.wait)
                self.addCleanup(child.terminate)
                worker['process'] = child
                world.panes[-1].update(agent='claude', name=args[2], agent_status='working', pid=child.pid)
                return {'result': {'started': True}}
            result = original(argv, **kwargs)
            if 'process-info' in argv and len(world.panes) >= 3 and argv[-1] == world.panes[-1]['pane_id']:
                child = worker['process']
                result['result']['process_info'] = {'shell_pid': shell.pid, 'foreground_processes': [
                    {'pid': shell.pid if worker['wrong_pid'] or not child else child.pid,
                     'argv': (expected + ['--print'] if worker['wrong_argv'] else expected)
                             if child else ['/bin/sh', '-c', 'read value']}]}
            return result
        with patch.object(placement, 'native', native):
            opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                '--herdr-session', 'fixture', '--launch-file', str(launch_file)]), self.root)['placement']
            bound = tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
                '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), self.root)['task']
            self.assertEqual(bound['attempts'][-1]['binding_state'], 'allocated_not_started')
            worker['inject_hold'] = True
            with self.assertRaisesRegex(ValueError, 'exclusion_violation_needs_owner'):
                tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
            self.assertFalse(any(call[3:5] == ['agent', 'start'] for call in world.calls))
            cleared = tasks.read_task(self.root, task)
            cleared.pop('policy_hold')
            tasks.save_task(self.root, cleared)
            try:
                result = tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
            except (ValueError, KeyError, OSError) as error:
                self.fail('valid native start was refused: ' + str(error))
            self.assertEqual(result['native_start']['state'], 'started')
            saved = tasks.read_task(self.root, task)
            expected_name[0] = saved['attempts'][-1]['agent']
            self.assertTrue(placement.verify_started_attempt(self.root, saved, saved['attempts'][-1]))
            start_file = Path(saved['attempts'][-1]['native_start']['receipt'])
            start_bytes = start_file.read_bytes()
            start_file.write_bytes(start_bytes + b' ')
            with self.assertRaisesRegex(ValueError, 'start receipt changed'):
                placement.verify_started_attempt(self.root, saved, saved['attempts'][-1])
            start_file.write_bytes(start_bytes)
            worker['wrong_argv'] = True
            with self.assertRaisesRegex(ValueError, 'argv differs'):
                placement.verify_started_attempt(self.root, saved, saved['attempts'][-1])
            saved['attempts'][-1]['observed_model'] = 'opus'
            saved['attempts'][-1]['observed_effort'] = 'high'
            tasks.save_task(self.root, saved)
            transcript = self.root / task / 'unread-transcript.jsonl'
            transcript.write_text('{}\n')
            observe = tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                '--transcript', str(transcript), '--launch-prompt', 'fixture prompt'])
            with self.assertRaisesRegex(ValueError, 'argv differs'):
                tasks.run(observe, self.root)
            invalid = tasks.read_task(self.root, task)
            self.assertIsNone(invalid['attempts'][-1]['observed_model'])
            self.assertNotIn('quota_selection', invalid)
            worker['wrong_argv'] = False
            tasks.save_task(self.root, saved)
            worker['wrong_pid'] = True
            with self.assertRaisesRegex(ValueError, 'executable differs'):
                placement.verify_started_attempt(self.root, saved, saved['attempts'][-1])
            worker['wrong_pid'] = False
            from datetime import datetime, timezone
            current = tasks.read_task(self.root, task)
            session = current['attempts'][-1]['launch_plan']['native_session_id']
            project = re.sub(r'[^A-Za-z0-9-]', '-', str(self.repo))
            native_log = self.home / '.claude' / 'projects' / project / (session + '.jsonl')
            native_log.parent.mkdir(parents=True)
            now = datetime.now(timezone.utc).isoformat()
            rows = [{'type': 'user', 'sessionId': session, 'cwd': str(self.repo),
                     'timestamp': now, 'message': {'content': 'fixture prompt'}},
                    {'type': 'assistant', 'sessionId': session, 'cwd': str(self.repo),
                     'timestamp': now, 'effort': 'high', 'message': {'model': 'opus'}}]
            native_log.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            with self.assertRaisesRegex(ValueError, 'assertion on the derived source'):
                tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                    '--transcript', str(transcript), '--launch-prompt', 'fixture prompt']), self.root)
            observed = tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                '--transcript', str(native_log), '--launch-prompt', 'fixture prompt']), self.root)
            self.assertEqual(observed['observed'], {'model': 'opus', 'effort': 'high'})
            saved = tasks.read_task(self.root, task)
            binding = saved['attempts'][-1]['native_binding']
            self.assertTrue(placement.verify_policy_binding(self.root, saved, saved['attempts'][-1], binding))
            receipt_path = Path(binding['receipt'])
            receipt_bytes = receipt_path.read_bytes()
            receipt_path.write_bytes(receipt_bytes + b' ')
            with self.assertRaisesRegex(ValueError, 'receipt changed'):
                placement.verify_policy_binding(self.root, saved, saved['attempts'][-1], binding)
            receipt_path.write_bytes(receipt_bytes)
            # N12: a pending permission dialog is re-read from the bound live terminal; the
            # controller's saved file must equal it, and only the evidenced Claude shape counts.
            dialog = ('Bash command\n  git push -u origin fix/x\nDo you want to proceed?\n'
                      '\u276f 1. Yes\n  2. Yes, and don\'t ask again\n  3. No, and tell Claude what to do differently (esc)\n')
            before_dialog = tasks.read_task(self.root, task)
            screens = iter(range(100))
            def policy_dialog(text):
                screen_file = self.root / task / ('policy-screen-%d.txt' % next(screens))
                screen_file.write_text(text)
                return tasks.run(tasks.parser().parse_args(['policy-dialog', task, '--owner', self.owner,
                    '--screen-ref', str(screen_file),
                    '--screen-sha256', hashlib.sha256(screen_file.read_bytes()).hexdigest()]), self.root)
            worker['screen'] = dialog
            with self.assertRaisesRegex(ValueError, 'differs from the bound native terminal'):
                policy_dialog(dialog.replace('git push', 'git status'))
            refusals = (('rate dialog', 'Approaching rate limits. Switch models?\nDo you want to proceed?\n'
                         '\u276f 1. Yes\n  2. No\n', 'never a policy screen'),
                        ('generic error', 'Error: connection reset by peer\n', 'no recognized native permission dialog'),
                        ('question in prose', 'I will ask: Do you want to proceed?\nDone.\n',
                         'no recognized native permission dialog'))
            for name, text, message in refusals:
                worker['screen'] = text
                with self.subTest(screen=name), self.assertRaisesRegex(ValueError, message):
                    policy_dialog(text)
            worker['screen'] = dialog
            worker['wrong_argv'] = True
            with self.assertRaisesRegex(ValueError, 'argv differs'):
                policy_dialog(dialog)
            worker['wrong_argv'] = False
            self.assertNotIn('policy_hold', tasks.read_task(self.root, task))
            codex = dict(saved['attempts'][-1], kind='codex')
            with self.assertRaisesRegex(ValueError, 'no evidenced native permission dialog shape for codex'):
                placement.verify_policy_screen(self.root, saved, codex, self.root / task / 'policy-screen-0.txt', '0' * 64)
            try:
                recorded = policy_dialog(dialog)
            except ValueError as error:
                self.fail('the live Claude permission dialog was refused: ' + str(error))
            self.assertTrue(recorded['recorded'])
            held = tasks.read_task(self.root, task)
            self.assertEqual((held['policy_hold']['classification'], held['policy_hold']['source_receipt']['line']),
                             ('policy_unclassified', 3))
            self.assertEqual(held['state'], 'needs-user')
            tasks.save_task(self.root, before_dialog)
            worker['screen'] = 'Rate limit reached; try again later.\n'
            raw = native_log.read_bytes()
            native_log.write_bytes(raw.replace(b'"opus"', b'"fake"'))
            with self.assertRaisesRegex(ValueError, 'prefix changed'):
                placement.verify_policy_binding(self.root, saved, saved['attempts'][-1], binding)
            native_log.write_bytes(raw)
            events = tasks.read_lineage_index(self.root, saved['origin'])['entries']
            self.assertEqual([event['kind'] for event in events],
                             ['member', 'reserve', 'allocation_intent', 'allocated_shell', 'start_intent', 'start'])
            self.assertEqual(len([call for call in world.calls if call[3:5] == ['agent', 'start']]), 1)
            with self.assertRaises(ValueError):
                tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
            self.assertEqual(len([call for call in world.calls if call[3:5] == ['agent', 'start']]), 1)
            stop = tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'needs-user',
                                               '--note', 'fixture stopped'])
            tasks.run(stop, self.root)
            settle = tasks.parser().parse_args(['settle', task, '--owner', self.owner,
                '--session-id', session, '--note', 'fixture stopped',
                '--evidence', 'fixture process and group checks'])
            child = worker['process']
            worker['process'] = None
            with self.assertRaisesRegex(ValueError, 'process group still has'):
                placement.verify_stopped_attempt(self.root, saved, saved['attempts'][-1])
            with self.assertRaisesRegex(ValueError, 'process group still has'):
                tasks.run(settle, self.root)
            self.assertFalse(tasks.read_task(self.root, task)['worker_settled'])
            child.terminate()
            child.wait()
            world.panes[-1]['agent_status'] = 'done'
            detached = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', str(self.root / task)],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        start_new_session=True)
            self.addCleanup(detached.wait)
            self.addCleanup(detached.terminate)
            with self.assertRaisesRegex(ValueError, 'attributed worker processes remain'):
                tasks.run(settle, self.root)
            detached.terminate()
            detached.wait()
            settled = tasks.run(settle, self.root)['task']
            self.assertTrue(settled['worker_settled'])
            previous = settled['attempts'][-1]
            self.assertEqual(tasks.validate_claude_session_reservation(
                self.root, settled, previous['launch_plan'], True, previous), session)
            later_selection = copy.deepcopy(settled)
            later_selection['quota_selection'] = {'source': {'sha256': 'f' * 64}}
            self.assertEqual(tasks.validate_claude_session_reservation(
                self.root, later_selection, later_selection['attempts'][-1]['launch_plan'], True,
                later_selection['attempts'][-1]), session)
            settlement = settled['history'][-1]['settlement']
            self.assertEqual(settlement['evidence_class'], placement.SETTLEMENT_EVIDENCE_CLASS)
            self.assertEqual(settlement['attributed_live_pids'], [])
            self.assertGreater(settlement['scan_counts']['stat_readable'], 0)
            self.assertTrue(placement.verify_lineage_settled(self.root, settled))
            missing_class = copy.deepcopy(settled)
            missing_class['history'][-1]['settlement'].pop('evidence_class')
            self.assertFalse(placement.verify_lineage_settled(self.root, missing_class))
            inspection = placement.capture_interruption_screen(self.root, settled, settled['attempts'][-1])
            self.assertEqual(Path(inspection['path']).read_text(), 'Rate limit reached; try again later.\n')
            self.assertEqual(inspection['matched'], 'rate limit')
            self.assertEqual(inspection['attempt'], 1)
            self.assertEqual(inspection['terminal_id'], opened['terminal_id'])
            self.assertEqual(hashlib.sha256(Path(inspection['path']).read_bytes()).hexdigest(), inspection['sha256'])
            settled['interruption_inspections'] = [inspection]
            evidence = {'source': 'controller_screen', 'path': inspection['path'], 'sha256': inspection['sha256']}
            verified = placement.verify_quota_interruption(self.root, settled, settled['attempts'][-1], evidence)
            self.assertTrue(verified['screen_confirmed'])
            self.assertFalse(verified['front_available'])
            foreign = copy.deepcopy(settled)
            foreign['interruption_inspections'][0]['attempt'] = 2
            with self.assertRaisesRegex(ValueError, 'another attempt'):
                placement.verify_quota_interruption(self.root, foreign, foreign['attempts'][-1], evidence)
            with self.assertRaisesRegex(ValueError, 'not registered'):
                placement.verify_quota_interruption(self.root, settled, settled['attempts'][-1],
                                                     {**evidence, 'sha256': '0' * 64})
            screen = Path(inspection['path'])
            screen.write_text('Rate limit forged\n')
            with self.assertRaisesRegex(ValueError, 'digest changed'):
                placement.verify_quota_interruption(self.root, settled, settled['attempts'][-1], evidence)

            # Synthetic Codex-shaped RPCs exercise real receipt and process checks;
            # the only process started by this test remains inert Python.
            from datetime import datetime, timedelta, timezone
            codex = copy.deepcopy(settled)
            attempt = codex['attempts'][-1]
            attempt['kind'] = 'codex'
            executable = str(NATIVE)
            exe_stat = placement.native_executable_stat(executable)
            plan = {'codex_home': str(self.home / 'codex-profile'), 'native_executable': executable,
                    'native_executable_stat': exe_stat}
            plan_file = self.root / task / 'synthetic-codex-plan.json'
            plan_file.write_text(json.dumps(plan))
            attempt['plan'], attempt['launch_plan'] = str(plan_file), plan
            plan_sha = hashlib.sha256(plan_file.read_bytes()).hexdigest()
            started = datetime.fromisoformat(attempt['native_start']['intent_at'])
            stopped_at = started + timedelta(microseconds=1)
            observed_at = stopped_at + timedelta(microseconds=1)
            def rpc(name, account, stamp):
                path = self.root / task / name
                body = {'id': 2, 'result': {'accountId': account, 'ordinaryUsageAllowed': False,
                    'rateLimits': {'limitId': 'codex', 'spendControlReached': False,
                                   'primary': {'usedPercent': 100, 'resetsAt': int(time.time()) + 3600}}}}
                path.write_text(json.dumps(body))
                path.chmod(0o600)
                return {'source': 'fixed_rpc', 'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                        'host': __import__('socket').gethostname(), 'codex_home': plan['codex_home'],
                        'account_sha256': hashlib.sha256(account.encode()).hexdigest(), 'plan_sha256': plan_sha,
                        'native_executable': executable, 'native_executable_stat': exe_stat,
                        'owner_epoch': placement.owner_epoch(codex), 'observed_at': stamp.isoformat(),
                        'process_proof': {'pid': os.getpid(), 'start_identity': 'fixture', 'executable_stat': exe_stat}}
            later = rpc('later-rpc.json', 'same-account', observed_at)
            later['interruption_context'] = {'task': task, 'attempt': 1, 'nonce': attempt['nonce'],
                'terminal_id': opened['terminal_id'], 'native_end': inspection['native_end'],
                'stopped_at': stopped_at.isoformat()}
            codex['quota_rpc_history'] = [later]
            check_rpc = lambda item: placement.verify_quota_interruption(self.root, codex, attempt, item)
            self.assertEqual(check_rpc(later)['account_continuity'],
                             'not proven (no pre-start receipt); same prepared home')
            earlier = rpc('earlier-rpc.json', 'same-account', started - timedelta(seconds=1))
            codex['quota_rpc_history'] = [earlier, later]
            self.assertEqual(check_rpc(later)['account_continuity'], 'matching pre-start account hash; same prepared home')
            mismatch = rpc('mismatch-rpc.json', 'different-account', started - timedelta(seconds=1))
            codex['quota_rpc_history'] = [mismatch, later]
            with self.assertRaisesRegex(ValueError, 'differs from pre-start'):
                check_rpc(later)
            for field in ('codex_home', 'native_executable_stat'):
                altered = dict(later, **{field: 'foreign'})
                codex['quota_rpc_history'] = [altered]
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'identity changed'):
                    check_rpc(altered)
            # Exercise both real ledger adapters with the same fake native receiver.
            attempt['native_session'] = '63203c83-4313-414d-a39a-981ab955448c'
            codex['quota_rpc_history'] = [later]
            tasks.save_task(self.root, codex)
            command = tasks.parser().parse_args(['quota-interrupt', task, '--owner', self.owner,
                '--receipt-sha256', later['sha256'], '--remainder', 'finish fixture'])
            rpc_episode = tasks.run(command, self.root)['quota_episode']
            self.assertEqual(rpc_episode['state'], 'question_delivery_pending')
            self.assertEqual(rpc_episode['quota_status'], 'exhausted')
            self.assertEqual(rpc_episode['account_continuity'], 'not proven (no pre-start receipt); same prepared home')
            codex['quota_episode'] = {**rpc_episode, 'state': 'completed'}
            codex['quota_rpc_history'] = []
            tasks.save_task(self.root, codex)
            command = tasks.parser().parse_args(['interruption-inspect', task, '--owner', self.owner])
            captured = tasks.run(command, self.root)['inspection']
            command = tasks.parser().parse_args(['quota-interrupt', task, '--owner', self.owner,
                '--screen-ref', captured['path'], '--screen-sha256', captured['sha256'], '--remainder', 'finish fixture'])
            episode = tasks.run(command, self.root)['quota_episode']
            self.assertEqual(episode['state'], 'question_delivery_pending')
            self.assertFalse(episode['front_available'])
            self.assertEqual(episode['quota_status'], 'unknown')
            self.assertEqual(episode['terminal_id'], opened['terminal_id'])
            answer = {'kind': 'owner decision via question tool', 'task': task, 'request': episode['request_path'],
                'verified_by_front': 'synthetic controller attestation', 'question': episode['question'],
                'answer': episode['answer_by_choice']['wait_same'], 'asked_by': self.owner,
                'at': datetime.now(timezone.utc).isoformat(), 'choice': 'wait_same',
                'episode': {'harness': 'codex', 'generation': episode['generation'], 'owner_epoch': episode['owner_epoch'],
                            'attempt': 1, 'terminal_id': opened['terminal_id']},
                'lineage': {'digest': episode['lineage_digest']},
                'granted': {'remainder_digest': episode['remainder_digest'], 'exclusions_digest': episode['exclusions_digest']}}
            answer_path = self.root / task / 'synthetic-owner-answer.json'
            answer_path.write_text(json.dumps(answer))
            command = tasks.parser().parse_args(['quota-resolve', task, '--owner', self.owner,
                '--decision-file', str(answer_path), '--decision-sha256', hashlib.sha256(answer_path.read_bytes()).hexdigest(),
                '--decision-key', '/answer'])
            resolved = tasks.run(command, self.root)['task']['quota_episode']
            self.assertEqual(resolved['state'], 'quota_reset_wait')
            self.assertTrue(resolved['front_available'])
            self.assertEqual(resolved['front_evidence_class'], 'controller-attested decision file')

    def exercise_hc_start(self, mode='ok'):
        import placement
        import inspect
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        args = tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                                         '--hc-session', 'fixture', '--launch-file', str(launch_file)])
        original = world.native
        current_attempt = tasks.read_task(self.root, task)['attempts'][-1]
        expected = ['claude', '--name', current_attempt['agent'], '--model', 'opus', '--effort', 'high',
                    '--append-system-prompt-file', str(self.home / '.agents/profiles/dev.claude.md'),
                    '--session-id', current_attempt['launch_plan']['native_session_id'], 'fixture prompt',
                    *current_attempt['launch_options']]
        foreground_reads = [0]
        foreground_frame = [None]
        worker_process = [None]
        if mode == 'preexisting':
            worker_process[0] = subprocess.Popen([str(NATIVE), '60'],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            self.addCleanup(worker_process[0].wait)
            self.addCleanup(worker_process[0].terminate)
            time.sleep(.05)
        def native(argv, **kwargs):
            if argv[:2] == ['hc', 'run'] and '--' in argv:
                before = tasks.read_task(self.root, task)
                self.assertEqual(before['attempts'][-1]['native_start']['state'], 'intent')
                kinds = [item['kind'] for item in tasks.read_lineage_index(self.root, before['origin'])['entries']]
                self.assertEqual(kinds[-2:], ['allocation_intent', 'start_intent'])
            result = original(argv, **kwargs)
            if argv[:2] == ['hc', 'run'] and '--' in argv:
                time.sleep(.03)
                child = worker_process[0] if mode == 'preexisting' else subprocess.Popen(
                    [str(NATIVE), '60'], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                if mode != 'preexisting':
                    self.addCleanup(child.wait)
                    self.addCleanup(child.terminate)
                worker_process[0] = child
                item = world.terminals[result['address']]
                item['created_ms'] = int(time.time() * 1000)
                item['pid'] = child.pid
                item['foreground'] = {'pid': child.pid, 'argv': expected + (['--print'] if mode == 'argv' else [])}
                if mode == 'lost':
                    raise TimeoutError('fixture response lost after hc process creation')
            if argv[:3] == ['hc', 'get', '--json'] and argv[3] != 't1':
                frames = [frame.frame for frame in inspect.stack() if frame.function == 'attest_live_process']
                if frames:
                    if frames[0] is not foreground_frame[0]:
                        foreground_frame[0], foreground_reads[0] = frames[0], 0
                    foreground_reads[0] += 1
                    if mode == 'readback' and foreground_reads[0] == 2:
                        result['foreground']['pid'] += 1
            return result
        with patch.object(placement, 'native', native):
            if mode not in {'ok', 'reap_race'}:
                error_type = TimeoutError if mode == 'lost' else ValueError
                expected_error = {'lost': 'response lost', 'readback': 'foreground changed',
                                  'argv': 'argv differs', 'preexisting': 'predates its start intent'}[mode]
                with self.assertRaisesRegex(error_type, expected_error):
                    tasks.run(args, self.root)
                saved = tasks.read_task(self.root, task)
                self.assertTrue(saved['attempts'][-1]['start_unknown'])
                self.assertNotIn('quota_selection', saved)
                if mode in {'argv', 'readback', 'preexisting'}:
                    self.assertEqual(saved['attempts'][-1]['placement']['publication_state'], 'not-started')
                runs = len([call for call in world.calls if call[:2] == ['hc', 'run'] and '--' in call])
                if mode == 'lost':
                    reconciled = tasks.run(tasks.parser().parse_args(['reconcile-start', task, '--owner', self.owner]), self.root)
                    self.assertEqual(reconciled['reconciliation']['reason'], 'matched_process_but_missing_hc_run_receipt')
                    self.assertEqual(reconciled['reconciliation']['matching_terminals'], 1)
                    self.assertEqual(reconciled['task']['state'], 'needs-user')
                    self.assertTrue(reconciled['task']['attempts'][-1]['start_unknown'])
                    self.assertFalse(reconciled['task']['attempts'][-1].get('native_started', False))
                    self.assertNotIn('creation_receipt', reconciled['task']['attempts'][-1]['placement'])
                    original_address = reconciled['reconciliation']['terminal_id']
                    duplicate = copy.deepcopy(world.terminals[original_address])
                    duplicate['address'] = 'tduplicate'
                    world.terminals['tduplicate'] = duplicate
                    ambiguous = tasks.run(tasks.parser().parse_args(['reconcile-start', task, '--owner', self.owner]), self.root)
                    self.assertEqual(ambiguous['reconciliation']['reason'], 'ambiguous_hc_terminal_inventory')
                    self.assertEqual(ambiguous['reconciliation']['matching_terminals'], 2)
                    world.terminals.pop('tduplicate')
                    created_ms = world.terminals[original_address]['created_ms']
                    world.terminals[original_address]['created_ms'] = created_ms - 3600000
                    older = tasks.run(tasks.parser().parse_args(['reconcile-start', task, '--owner', self.owner]), self.root)
                    self.assertEqual(older['reconciliation']['reason'], 'hc_reconciliation_unverified')
                    self.assertIn('predates', older['reconciliation']['detail'])
                    world.terminals[original_address]['created_ms'] = created_ms
                with self.assertRaises(ValueError):
                    tasks.run(args, self.root)
                self.assertEqual(runs, len([call for call in world.calls if call[:2] == ['hc', 'run'] and '--' in call]))
                return
            try:
                opened = tasks.run(args, self.root)['placement']
            except (ValueError, OSError, KeyError, TypeError) as error:
                self.fail('valid hc native start was refused: ' + str(error))
            saved = tasks.read_task(self.root, task)
            self.assertTrue(saved['attempts'][-1]['native_started'])
            self.assertTrue(placement.verify_started_attempt(self.root, saved, saved['attempts'][-1]))
            saved['attempts'][-1]['observed_model'] = 'opus'
            saved['attempts'][-1]['observed_effort'] = 'high'
            tasks.save_task(self.root, saved)
            world.terminals[opened['pane']]['foreground']['argv'] = expected + ['--print']
            transcript = self.root / task / 'hc-unread-transcript.jsonl'
            transcript.write_text('{}\n')
            observe = tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                '--transcript', str(transcript), '--launch-prompt', 'fixture prompt'])
            with self.assertRaisesRegex(ValueError, 'argv differs'):
                tasks.run(observe, self.root)
            invalid = tasks.read_task(self.root, task)
            self.assertIsNone(invalid['attempts'][-1]['observed_model'])
            self.assertNotIn('quota_selection', invalid)
            world.terminals[opened['pane']]['foreground']['argv'] = expected
            tasks.save_task(self.root, saved)
            bound = tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
                '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), self.root)['task']
            self.assertTrue(bound['attempts'][-1]['native_started'])
            creation = json.loads(Path(opened['creation_receipt']).read_text())
            creation['intent_sha256'] = '0' * 64
            forged_path = self.root / task / 'foreign-creation.json'
            forged_path.write_text(json.dumps(creation))
            forged = {**opened, 'creation_receipt': str(forged_path),
                      'creation_sha256': hashlib.sha256(forged_path.read_bytes()).hexdigest()}
            with self.assertRaisesRegex(ValueError, 'foreign start intent'):
                placement.check_receipt(forged)
            with self.assertRaisesRegex(ValueError, 'has not finished'):
                placement.verify_stopped_attempt(self.root, bound, bound['attempts'][-1])
            world.terminals[opened['pane']]['state'] = 'finished'
            with self.assertRaisesRegex(ValueError, 'process is still live'):
                placement.verify_stopped_attempt(self.root, bound, bound['attempts'][-1])
            if mode == 'reap_race':
                with proc_read_race(worker_process[0], 'stat', PermissionError(13, 'injected')) as raced:
                    with self.assertRaisesRegex(ValueError, 'process state is unavailable'):
                        placement.verify_stopped_attempt(self.root, bound, bound['attempts'][-1])
                self.assertEqual(raced, ['PermissionError'])
                with proc_read_race(worker_process[0], 'stat') as raced:
                    try:
                        placement.verify_stopped_attempt(self.root, bound, bound['attempts'][-1])
                    except ValueError as error:
                        self.fail('a worker reaped between open and read was not treated as gone: ' + str(error))
                self.assertEqual(raced, [REAPED])
            worker_process[0].terminate()
            worker_process[0].wait()
            tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'needs-user',
                '--note', 'fixture completed']), self.root)
            settled = tasks.run(tasks.parser().parse_args(['settle', task, '--owner', self.owner,
                '--session-id', '63203c83-4313-414d-a39a-981ab955448c', '--note', 'fixture completed',
                '--evidence', 'fake receiver and OS process readback']), self.root)['task']
            self.assertTrue(placement.verify_lineage_settled(self.root, settled))
            settlement = settled['history'][-1]['settlement']
            self.assertEqual(settlement['evidence_class'], placement.SETTLEMENT_EVIDENCE_CLASS)
            self.assertEqual(settlement['attributed_live_pids'], [])

    def _hc_agy_started(self, prompt='hc agy fixture', check_tampered_launch=False):
        import placement
        world = self.world('hc')
        task = self.auto_agy_task(route='hc')
        launch, path = self.agy_launch(task, prompt=prompt)
        if check_tampered_launch:
            self.assertEqual(launch['env_set']['PATH'], os.environ['PATH'])
            tampered = self.root / task / 'tampered-launch.json'
            tampered.write_text(json.dumps(dict(launch, env_set={**launch['env_set'], 'PATH': '/wrong'})))
            with self.assertRaisesRegex(ValueError, 'differs from frozen'):
                tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                    '--hc-session', 'fixture', '--launch-file', str(tampered)]), self.root)
        state = {'process': None}
        original = world.native
        def native(argv, **kwargs):
            result = original(argv, **kwargs)
            if argv[:2] == ['hc', 'run'] and '--' in argv:
                time.sleep(.03)
                child = subprocess.Popen([str(NATIVE), '60'], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                self.addCleanup(child.wait)
                self.addCleanup(child.terminate)
                state['process'] = child
                item = world.terminals[result['address']]
                item['created_ms'] = int(time.time() * 1000)
                item['pid'] = child.pid
                item['foreground'] = {'pid': child.pid, 'argv': [str(NATIVE), *launch['argv'][1:]]}
            return result
        patcher = patch.object(placement, 'native', native)
        patcher.start()
        self.addCleanup(patcher.stop)
        opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--hc-session', 'fixture', '--launch-file', str(path)]), self.root)['placement']
        bound = tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
            '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), self.root)['task']
        self.assertTrue(bound['attempts'][-1]['native_started'])
        session = str(uuid.uuid4())
        agy_root = self.home / '.gemini' / 'antigravity-cli'
        transcript = agy_root / 'brain' / session / '.system_generated' / 'logs' / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        metadata = agy_root / 'cache' / 'conversation_metadata.json'
        metadata.parent.mkdir(parents=True)
        rows = [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': bound['attempts'][-1]['created_at'], 'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>'},
            {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2099-01-01T00:00:00Z', 'model': 'gemini-4-hydrogen-medium'},
        ]
        transcript.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        metadata.write_text(json.dumps({'conversations': {session: {'summary': {
            'ID': session, 'WorkspaceURIs': [self.repo.resolve().as_uri()]}}}}))
        return world, task, launch, opened, transcript, state['process']

    def test_auto_hc_agy_lifecycle_open_bind_observe_stop_settle_and_prune(self):
        import placement
        world, task, _launch, opened, transcript, worker_process = self._hc_agy_started(check_tampered_launch=True)
        observed = tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
            '--transcript', str(transcript), '--launch-prompt', 'hc agy fixture']), self.root)
        self.assertEqual(observed['observed'], {'model': 'gemini-4-hydrogen-medium', 'effort': 'medium'})
        world.terminals[opened['pane']]['state'] = 'finished'
        worker_process.terminate()
        worker_process.wait()
        tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'needs-user',
            '--note', 'hc agy settled']), self.root)
        settled = tasks.run(tasks.parser().parse_args(['settle', task, '--owner', self.owner,
            '--note', 'hc agy settled', '--evidence', 'hc finished and empty process group']), self.root)['task']
        self.assertTrue(placement.verify_lineage_settled(self.root, settled))
        pruned = tasks.run(tasks.parser().parse_args(['placement-prune', task, '--owner', self.owner,
            '--hc-session', 'fixture']), self.root)
        self.assertEqual(pruned['retained_anchor'], world.doc['spaces'][1]['tabs'][0]['root']['children'][0]['content']['terminal'])

    # Real agy shapes from the 2026-12-07 dispatch smoke (task 6e6b5988318f4d3e): the live hc status msg
    # and screen line, and the --log-file lines. Only the glog date/time prefix is rewritten to "now".
    AGY_CREDIT_SCREEN = '\u26a0 Your AI credits balance is too low to continue.\nError ID: f146d807-96b3-4c1c-a00b-aed167654b5d-301-2008\n'
    AGY_RESUME_SCREEN = '\nResume with -c (or command below):\nagy --conversation=5177b89c-f75e-4957-b2a0-48fabddd82a1'
    AGY_LOG_LINES = (
        'E{stamp}    1154 errorreport.go:282] agent executor error: generating and executing: transport error '
        '(ResourceExhausted, HTTP 429): Resource has been exhausted (e.g. check quota).: RESOURCE_EXHAUSTED (code 429): '
        'Resource has been exhausted (e.g. check quota).',
        'E{stamp}    1154 errorreport.go:282] generating and executing: transport error (ResourceExhausted, HTTP 429): '
        'Resource has been exhausted (e.g. check quota).: RESOURCE_EXHAUSTED (code 429): Resource has been exhausted '
        '(e.g. check quota).')
    AGY_LOGIN_LINE = ('E{stamp}     181 credits_manager.go:63] failed to refresh G1 credits: failed to get load code '
                      'assist response: error getting token source: You are not logged into Antigravity.')

    def _agy_log_stamp(self, moment):
        local = moment.astimezone()
        return local.strftime('%m%d %H:%M:%S.%f')

    def _finished_hc_agy(self, screen, drop_leaf=False):
        import placement
        world, task, _launch, opened, transcript, worker_process = self._hc_agy_started()
        tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
            '--transcript', str(transcript), '--launch-prompt', 'hc agy fixture']), self.root)
        world.terminals[opened['pane']]['state'] = 'finished'
        worker_process.terminate()
        worker_process.wait()
        if drop_leaf:
            self.drop_leaf(world, opened['pane'])
        tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'needs-user',
            '--note', 'agy stopped on credits']), self.root)
        tasks.run(tasks.parser().parse_args(['settle', task, '--owner', self.owner,
            '--note', 'agy stopped on credits', '--evidence', 'hc finished and empty process group']), self.root)
        before = placement.native
        reads = {'screen': screen}
        def native(argv, **kwargs):
            if argv[:3] == ['hc', 'read', '--json']:
                return json.dumps({'complete': True, 'how': 'screen', 'text': reads['screen']}, ensure_ascii=False)
            return before(argv, **kwargs)
        patch.object(placement, 'native', native).start()
        return task, opened, reads

    def _resolve_claude_remainder(self, task, episode, terminal_id):
        from datetime import datetime, timezone
        answer = {'kind': 'owner decision via question tool', 'task': task, 'request': episode['request_path'],
            'verified_by_front': 'synthetic controller attestation', 'question': episode['question'],
            'answer': episode['answer_by_choice']['authorize_claude_remainder'], 'asked_by': self.owner,
            'at': datetime.now(timezone.utc).isoformat(), 'choice': 'authorize_claude_remainder',
            'episode': {'harness': 'agy', 'generation': episode['generation'], 'owner_epoch': episode['owner_epoch'],
                        'attempt': 1, 'terminal_id': terminal_id},
            'lineage': {'digest': episode['lineage_digest']},
            'granted': {'remainder_digest': episode['remainder_digest'], 'exclusions_digest': episode['exclusions_digest']}}
        path = self.root / task / 'owner-answer-credits.json'
        path.write_text(json.dumps(answer))
        return tasks.run(tasks.parser().parse_args(['quota-resolve', task, '--owner', self.owner,
            '--decision-file', str(path), '--decision-sha256', hashlib.sha256(path.read_bytes()).hexdigest(),
            '--decision-key', '/answer']), self.root)['task']

    def _interrupt_from_inspection(self, task):
        try:
            captured = tasks.run(tasks.parser().parse_args(['interruption-inspect', task, '--owner', self.owner]),
                                 self.root)['inspection']
        except ValueError as error:
            self.fail('the agy credit stop was not accepted as quota evidence: ' + str(error))
        episode = tasks.run(tasks.parser().parse_args(['quota-interrupt', task, '--owner', self.owner,
            '--screen-ref', captured['path'], '--screen-sha256', captured['sha256'],
            '--remainder', 'finish the path table']), self.root)['quota_episode']
        return captured, episode

    def test_hc_agy_credit_screen_records_unknown_reset_episode_and_claude_remainder(self):
        import quota
        task, opened, _reads = self._finished_hc_agy(self.AGY_CREDIT_SCREEN)
        captured, episode = self._interrupt_from_inspection(task)
        self.assertEqual(captured['matched'], 'your ai credits balance is too low')
        self.assertNotIn('agy_log', captured)
        self.assertEqual((episode['harness'], episode['quota_status'], episode['reset'], episode.get('trigger_match')),
                         ('agy', 'unknown', None, 'your ai credits balance is too low'))
        self.assertEqual(episode['state'], 'question_delivery_pending')
        resolved = self._resolve_claude_remainder(task, episode, opened['terminal_id'])
        self.assertEqual(resolved['quota_episode']['state'], 'claude_remainder_pending')
        self.assertEqual(resolved['quota_episode']['owner_grant']['resolution'], 'authorize_claude_remainder')
        self.assertIsNone(quota.dispatch_gate(resolved, 'claude', int(time.time())))
        self.assertEqual(quota.dispatch_gate(resolved, 'agy', int(time.time())), 'quota_episode_pending')

    def test_hc_agy_stopped_screen_falls_back_to_its_own_log_exhaustion_line(self):
        from datetime import datetime, timedelta, timezone
        task, opened, _reads = self._finished_hc_agy(self.AGY_RESUME_SCREEN)
        started = datetime.fromisoformat(tasks.read_task(self.root, task)['attempts'][-1]['native_start']['intent_at'])
        log = self.root / task / 'agy-cli-1.log'
        # A line from before this attempt's start and the startup login noise never count.
        old = self.AGY_LOG_LINES[0].format(stamp=self._agy_log_stamp(started - timedelta(minutes=5)))
        login = self.AGY_LOGIN_LINE.format(stamp=self._agy_log_stamp(started + timedelta(seconds=1)))
        log.write_text(old + '\n' + login + '\n')
        with self.assertRaisesRegex(ValueError, 'no recognized quota or limit text'):
            tasks.run(tasks.parser().parse_args(['interruption-inspect', task, '--owner', self.owner]), self.root)
        stamp = self._agy_log_stamp(min(started + timedelta(seconds=2), datetime.now(timezone.utc)))
        fresh = [line.format(stamp=stamp) for line in self.AGY_LOG_LINES]
        log.write_text(old + '\n' + login + '\n' + '\n'.join(fresh) + '\n')
        captured, episode = self._interrupt_from_inspection(task)
        self.assertEqual(captured['matched'], 'resource_exhausted (code 429)')
        self.assertEqual([item['line'] for item in captured['agy_log']['lines']], [3, 4])
        self.assertNotIn('not logged into', Path(captured['path']).read_text())
        self.assertEqual((episode['quota_status'], episode['reset'], episode.get('trigger_match')),
                         ('unknown', None, 'resource_exhausted (code 429)'))
        resolved = self._resolve_claude_remainder(task, episode, opened['terminal_id'])
        self.assertEqual(resolved['quota_episode']['state'], 'claude_remainder_pending')

    def test_hc_agy_inspection_refuses_unrecognized_login_and_permission_screens(self):
        task, _opened, reads = self._finished_hc_agy(self.AGY_RESUME_SCREEN)
        refusals = {'unrecognized': 'Error: connection reset by peer\n',
                    'login prompt': 'You are not logged in. Please sign in to continue.\n'
                                    + self.AGY_CREDIT_SCREEN,
                    'permission dialog': 'Rate limit reached\nDo you want to proceed?\n\u276f 1. Yes\n  2. No\n',
                    'credit text in prose': 'Your AI credit balance looks fine.\n'}
        for name, text in refusals.items():
            reads['screen'] = text
            with self.subTest(screen=name), self.assertRaisesRegex(ValueError, 'no recognized quota or limit text'):
                tasks.run(tasks.parser().parse_args(['interruption-inspect', task, '--owner', self.owner]), self.root)
        self.assertNotIn('interruption_inspections', tasks.read_task(self.root, task))
        self.assertIsNone(tasks.read_task(self.root, task).get('quota_episode'))

    def test_hc_agy_observe_refuses_tampered_foreground_argv(self):
        world, task, launch, opened, transcript, _worker_process = self._hc_agy_started()
        world.terminals[opened['pane']]['foreground']['argv'] = [str(NATIVE), *launch['argv'][1:], '--print']
        with self.assertRaisesRegex(ValueError, 'argv differs'):
            tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                '--transcript', str(transcript), '--launch-prompt', 'hc agy fixture']), self.root)
        self.assertNotIn('quota_selection', tasks.read_task(self.root, task))

    def test_auto_hc_agy_mise_shim_and_symlinks_open_bind_and_receive(self):
        import agy
        import placement
        import shutil
        for mode in ('mise-shim', 'latest-symlink', 'version-symlink'):
            with self.subTest(mode=mode):
                patch.stopall()
                sub_root = Path(self.tmp.name) / ('hc-agy-' + mode)
                sub_home = sub_root / 'home'
                state_root = sub_root / 'state'
                installs = sub_home / '.local/share/mise/installs'
                shims = sub_home / '.local/share/mise/shims'
                local_bin = sub_home / '.local/bin'
                targets = sub_home / '.mise-targets'
                ver_dir = installs / 'aqua-google-antigravity-antigravity-cli/1.5.25'
                other_dir = installs / 'aqua-google-antigravity-antigravity-cli/1.5.15'
                for directory in (sub_root, sub_home, state_root, sub_home / '.local',
                                  sub_home / '.local/share', sub_home / '.local/share/mise',
                                  installs, shims, local_bin, targets, ver_dir.parent, ver_dir, other_dir):
                    directory.mkdir(parents=True, exist_ok=True)
                    directory.chmod(0o700)
                # Keep the `native-sleep` basename: Ubuntu 26.04 ships uutils multicall sleep.
                executable = ver_dir / 'native-sleep'
                other_exe = other_dir / 'native-sleep'
                for dst in (executable, other_exe):
                    shutil.copy2(NATIVE, dst)
                    dst.chmod(0o700)
                (ver_dir / 'agy').symlink_to('native-sleep')
                (other_dir / 'agy').symlink_to('native-sleep')
                latest_dir = ver_dir.parent / 'latest'
                latest_dir.symlink_to('./1.5.25')
                latest_agy = latest_dir / 'agy'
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
                (shims / 'agy').symlink_to(mise_bin)
                mode_path = {
                    'mise-shim': str(shims),
                    'latest-symlink': str(latest_dir),
                    'version-symlink': str(ver_dir),
                }[mode] + os.pathsep + '/usr/bin:/bin'
                live_argv0 = {
                    'mise-shim': str(latest_agy),
                    'latest-symlink': str(latest_agy),
                    'version-symlink': 'agy',
                }[mode]
                self.root = state_root
                self.home = sub_home
                patch.object(Path, 'home', return_value=sub_home).start()
                patch.dict(os.environ, {'PATH': mode_path}).start()
                world = self.world('hc')
                origin = legacy_new_args(state_root, self.owner)
                origin[origin.index('--quota-policy') + 1] = 'auto-v1'
                pos = origin.index('--legacy-reason')
                del origin[pos:pos + 2]
                task = tasks.run(tasks.parser().parse_args(['new', '--owner', self.owner,
                    '--topic', 'agy hc ' + mode, '--cwd', str(self.repo), '--scope', 'task-local',
                    '--acceptance', 'fixture', '--linear-waiver', 'fixture', *origin]), state_root)['task']['id']
                directory = state_root / task
                exe_stat = agy.executable_stat(executable)
                catalog = directory / 'agy-catalog.json'
                catalog.write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
                    'executable_stat': exe_stat,
                    'models': [{'id': name, 'label': label} for name, label in self.AGY_LABELS.items()]}))
                saved_task = tasks.read_task(state_root, task)
                plan = {'harness': 'agy', 'route': 'hc', 'cwd': str(self.repo), 'profile': 'dev',
                        'model': 'gemini-4-hydrogen-medium', 'effort': 'medium', 'reason': 'owner agy cell',
                        'task_id': task, 'owner_epoch': placement.owner_epoch(saved_task),
                        'origin_receipt_sha256': saved_task['origin']['receipt_sha256'], 'profile_isolated': False,
                        'launch_ready': False, 'native_route_supported': True, 'profile_file': None,
                        'instruction_bytes': None, 'instruction_sha256': None,
                        'argv': ['agy', '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium'],
                        'env_set': {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}, 'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL'],
                        'catalog_path': str(catalog), 'catalog_sha256': hashlib.sha256(catalog.read_bytes()).hexdigest(),
                        'native_executable': str(executable), 'native_executable_stat': exe_stat}
                plan_file = directory / 'agy-plan.json'
                plan_file.write_text(json.dumps(plan))
                selection = {'schema': 'quota-selection-request-v1', 'task_id': task,
                    'owner_epoch': placement.owner_epoch(saved_task),
                    'origin_receipt_sha256': saved_task['origin']['receipt_sha256'],
                    'work_type': 'Implementation, well specified', 'stage': None, 'review_author': None,
                    'failed_check': False, 'long_work': False, 'base_models': None, 'profile': 'dev', 'route': 'hc',
                    'allowed_harnesses': ['agy'], 'required_tools': [],
                    'plans': {'agy': {'path': str(plan_file), 'sha256': hashlib.sha256(plan_file.read_bytes()).hexdigest()}}}
                request = directory / 'selection.json'
                request.write_text(json.dumps(selection))
                tasks.run(tasks.parser().parse_args(['quota', task, '--owner', self.owner,
                    '--selection-file', str(request),
                    '--selection-sha256', hashlib.sha256(request.read_bytes()).hexdigest()]), state_root)
                tasks.run(tasks.parser().parse_args(['attempt', task, '--owner', self.owner, '--kind', 'agy',
                    '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium', '--profile', 'dev',
                    '--route', 'hc', '--default-plan', str(plan_file), '--reason', 'owner agy cell']), state_root)
                prompt = 'hc agy ' + mode
                launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                    '--prompt', prompt]), state_root)
                launch_path = directory / 'launch-1.json'
                launch_path.write_text(json.dumps(launch))
                original = world.native
                def native(argv, **kwargs):
                    result = original(argv, **kwargs)
                    if argv[:2] == ['hc', 'run'] and '--' in argv:
                        time.sleep(.03)
                        child = subprocess.Popen([str(executable), '60'],
                                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                 stderr=subprocess.DEVNULL, start_new_session=True)
                        self.addCleanup(child.wait)
                        self.addCleanup(child.terminate)
                        item = world.terminals[result['address']]
                        item['created_ms'] = int(time.time() * 1000)
                        item['pid'] = child.pid
                        item['foreground'] = {'pid': child.pid, 'argv': [live_argv0, *launch['argv'][1:]]}
                    return result
                with patch.object(placement, 'native', native):
                    opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                        '--hc-session', 'fixture', '--launch-file', str(launch_path)]), state_root)['placement']
                    bound = tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
                        '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), state_root)['task']
                    self.assertTrue(bound['attempts'][-1]['native_started'])
                    self.assertEqual(bound['attempts'][-1]['native_start']['state'], 'started')
                    session = str(uuid.uuid4())
                    agy_root = sub_home / '.gemini' / 'antigravity-cli'
                    transcript = agy_root / 'brain' / session / '.system_generated' / 'logs' / 'transcript.jsonl'
                    transcript.parent.mkdir(parents=True)
                    metadata = agy_root / 'cache' / 'conversation_metadata.json'
                    metadata.parent.mkdir(parents=True)
                    rows = [
                        {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                         'created_at': bound['attempts'][-1]['created_at'],
                         'content': f'<USER_REQUEST>\n{prompt}\n</USER_REQUEST>'},
                        {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                         'created_at': '2099-01-01T00:00:00Z', 'model': 'gemini-4-hydrogen-medium'},
                    ]
                    transcript.write_text(''.join(json.dumps(r) + '\n' for r in rows))
                    metadata.write_text(json.dumps({'conversations': {session: {'summary': {
                        'ID': session, 'WorkspaceURIs': [self.repo.resolve().as_uri()]}}}}))
                    observed = tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                        '--transcript', str(transcript), '--launch-prompt', prompt]), state_root)
                    self.assertEqual(observed['observed'], {'model': 'gemini-4-hydrogen-medium', 'effort': 'medium'})
                    running = tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner,
                        '--state', 'running', '--note', 'worker running',
                        '--evidence', 'hc native start verified']), state_root)['task']
                    self.assertEqual(running['state'], 'running')
                    evidence = directory / 'evidence.txt'
                    evidence.write_text('verified hc agy ' + mode + '\n')
                    envelope = directory / 'envelope-1.json'
                    envelope.write_text(json.dumps({
                        'task_id': task, 'attempt': 1, 'status': 'done', 'summary': 'ok',
                        'artifacts': [str(evidence)],
                        'criteria': [{'criterion': 'fixture', 'status': 'pass', 'evidence': str(evidence)}],
                        'open_questions': [],
                    }))
                    received = tasks.run(tasks.parser().parse_args(['receive', task, '--owner', self.owner,
                        '--file', str(envelope)]), state_root)
                    self.assertEqual(received['state'], 'reviewing')
                    self.assertTrue(tasks.read_task(state_root, task).get('envelope_receipt'))
                    if mode == 'mise-shim':
                        (targets / 'agy').write_text(str(other_dir / 'agy') + '\n')
                        with self.assertRaisesRegex(ValueError, 'executable differs'):
                            tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                                '--transcript', str(transcript), '--launch-prompt', prompt]), state_root)

    def test_auto_hc_does_not_create_before_native_start_verifier_exists(self):
        self.exercise_hc_start()

    def test_hc_stop_check_treats_a_worker_reaped_between_open_and_read_as_gone(self):
        self.exercise_hc_start('reap_race')

    def test_hc_start_response_loss_is_unknown_and_never_retried(self):
        self.exercise_hc_start('lost')

    def test_hc_start_refuses_changed_foreground_readback(self):
        self.exercise_hc_start('readback')

    def test_hc_start_refuses_argv_outside_recipe(self):
        self.exercise_hc_start('argv')

    def test_hc_start_refuses_process_predating_intent(self):
        self.exercise_hc_start('preexisting')

    def hc_worker_native(self, world, context, skew=None):
        """hc fake whose `run` starts a real inert worker process with the frozen foreground argv."""
        original = world.native
        def native(argv, **kwargs):
            result = original(argv, **kwargs)
            if argv[:2] == ['hc', 'run'] and '--' in argv:
                time.sleep(.03)
                child = subprocess.Popen([str(NATIVE), '60'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, start_new_session=True)
                self.addCleanup(child.wait)
                self.addCleanup(child.terminate)
                item = world.terminals[result['address']]
                item.update(created_ms=int(time.time() * 1000), pid=child.pid,
                            foreground={'pid': child.pid, 'argv': list(context['expected'])})
                context.update(process=child, pane=result['address'])
                if skew is not None:
                    context['skew'][0] = skew
            return result
        return native

    def hc_lease_expiry_open(self, base_lease=False, expire=True):
        """hc worker-open whose 60 s selection lease expires while `hc run` creates the worker.

        This is the 2026-12-08 t52 sequence: the start intent is journaled inside the lease and
        the native process appears after it. `base_lease` restores the earlier behaviour, which
        refused the same start after creation and left it unpublished and unknown.
        """
        import placement
        from datetime import datetime as real_datetime, timedelta
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        reserved = tasks.read_task(self.root, task)
        # A process that predates the start intent, for the recovery identity check.
        early = subprocess.Popen([str(NATIVE), '60'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(early.wait)
        self.addCleanup(early.terminate)
        time.sleep(.05)
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        expected = ['claude', '--name', attempt['agent'], '--model', 'opus', '--effort', 'high',
                    '--append-system-prompt-file', str(self.home / '.agents/profiles/dev.claude.md'),
                    '--session-id', attempt['launch_plan']['native_session_id'], 'fixture prompt',
                    *attempt['launch_options']]
        skew = [0]
        class Clock(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=skew[0])
        context = dict(world=world, task=task, reserved=reserved, early=early, expected=expected, skew=skew,
                       launch_file=launch_file, reservation={'attempt': attempt['number'], 'nonce': attempt['nonce']})
        patch.object(placement, 'native', self.hc_worker_native(world, context, skew=61 if expire else None)).start()
        patch.object(tasks, 'datetime', Clock).start()
        if base_lease:
            patch.object(tasks, 'start_consumed_lease', lambda *args, **kwargs: False, create=True).start()
        context['expires_at'] = tasks.read_task(self.root, task)['quota_selection']['decision']['expires_at']
        args = tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                                         '--hc-session', 'fixture', '--launch-file', str(launch_file)])
        try:
            context['opened'] = tasks.run(args, self.root)['placement']
        except ValueError as error:
            if not base_lease:
                raise
            context['error'] = str(error)
        return context

    def renew_selection(self, task):
        request = self.root / task / 'selection.json'
        return tasks.run(tasks.parser().parse_args(['quota', task, '--owner', self.owner, '--selection-file', str(request),
            '--selection-sha256', hashlib.sha256(request.read_bytes()).hexdigest()]), self.root)

    SELECTION_HISTORY_LIMIT = 16   # the documented maximum of quota_selection_history (tasks_impl.py)

    def register_selection_copy(self, task, name):
        """Register the fixture's selection request again from a copy named `name`: a selection with a new source."""
        directory = self.root / task
        request = directory / name
        request.write_bytes((directory / 'selection.json').read_bytes())
        tasks.run(tasks.parser().parse_args(['quota', task, '--owner', self.owner, '--selection-file', str(request),
            '--selection-sha256', hashlib.sha256(request.read_bytes()).hexdigest()]), self.root)
        return str(request)

    def test_lease_renewals_keep_the_selection_history_small(self):
        # 2026-12-21: renewing a running worker's 60-second lease about once a minute appended a full copy of the
        # replaced selection each time; two tasks reached 51 copies (109 KB) in two hours.
        import ledger_model
        from datetime import datetime as real_datetime, timedelta
        self.world()
        task = self.auto_claude_task()
        registered = tasks.read_task(self.root, task)
        skew = [0]
        class Clock(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=skew[0])
        patch.object(tasks, 'datetime', Clock).start()
        path = tasks.task_path(self.root, task)
        for _ in range(40):
            skew[0] += 70
            before = json.loads(path.read_bytes())
            self.renew_selection(task)
            changes, _ = ledger_model.task_changes(before, json.loads(path.read_bytes()))
            self.assertLessEqual({change['op'] for change in changes if change['path'][0] == 'quota_selection_history'},
                                 {'append'}, 'a renewal changed or removed a selection history entry')
        saved = tasks.read_task(self.root, task)
        history = saved['quota_selection_history']
        # Kept: the registered selection the reservation replaced, and the reserved selection as first issued.
        self.assertEqual(history, [registered['quota_selection_history'][0], registered['quota_selection']])
        self.assertLess(len(json.dumps(history)), 8 * 1024)
        self.assertEqual(saved['quota_selection']['reservation'], registered['quota_selection']['reservation'])
        self.assertGreaterEqual(saved['quota_selection']['decision']['issued_at'],
                                registered['quota_selection']['decision']['issued_at'] + 40 * 70)
        self.assertEqual(sum(item.get('note') == 'Registered recomputed quota selection' for item in saved['history']),
                         41, 'each renewal stays in the task history')

    def test_renewals_of_a_started_worker_keep_the_selection_history_small(self):
        # Opening and starting the worker moves the reserved selection's lineage position, as the live renewals did
        # (19 moves in two hours); a selection that changed only there and in its lease keeps no copy.
        context = self.hc_lease_expiry_open(expire=False)
        task, reserved = context['task'], context['reserved']
        for _ in range(5):
            context['skew'][0] += 70
            self.renew_selection(task)
        saved = tasks.read_task(self.root, task)
        self.assertNotEqual(saved['quota_selection']['context']['index_head'],
                            reserved['quota_selection']['context']['index_head'])
        self.assertEqual(saved['quota_selection_history'],
                         [reserved['quota_selection_history'][0], reserved['quota_selection']])

    def test_selection_history_keeps_each_new_source_up_to_its_limit(self):
        self.world()
        task = self.auto_claude_task(reserve=False)
        replaced = [str(self.root / task / 'selection.json')]
        kept = []
        for index in range(self.SELECTION_HISTORY_LIMIT + 4):
            source = self.register_selection_copy(task, f'selection-{index}.json')
            history = tasks.read_task(self.root, task)['quota_selection_history']
            self.assertEqual(history[:len(kept)], kept, 'a registration changed or removed an earlier entry')
            kept = history
            replaced.append(source)
        saved = tasks.read_task(self.root, task)
        self.assertEqual([entry['source']['path'] for entry in saved['quota_selection_history']],
                         replaced[:self.SELECTION_HISTORY_LIMIT])
        self.assertEqual(saved['quota_selection']['source']['path'], replaced[-1])

    def test_selection_history_keeps_a_return_to_an_earlier_source(self):
        self.world()
        task = self.auto_claude_task(reserve=False)
        sources = [str(self.root / task / 'selection.json')]
        for name in ('a.json', 'b.json', 'a.json', 'b.json'):
            sources.append(self.register_selection_copy(task, name))
        history = tasks.read_task(self.root, task)['quota_selection_history']
        self.assertEqual([entry['source']['path'] for entry in history], sources[:-1])

    def test_selection_history_over_the_limit_keeps_every_entry(self):
        # Tasks saved before the limit hold up to 51 entries; the ledger never rewrites them.
        self.world()
        task = self.auto_claude_task(reserve=False)
        saved = tasks.read_task(self.root, task)
        earlier = []
        for index in range(self.SELECTION_HISTORY_LIMIT + 3):
            entry = copy.deepcopy(saved['quota_selection'])
            entry['source']['path'] = str(self.root / task / f'old-{index}.json')
            earlier.append(entry)
        saved['quota_selection_history'] = earlier
        tasks.save_task(self.root, saved)
        self.register_selection_copy(task, 'next.json')
        self.assertEqual(tasks.read_task(self.root, task)['quota_selection_history'], earlier)

    def test_hc_lease_expiry_during_native_run_finishes_the_same_start(self):
        import placement
        try:
            context = self.hc_lease_expiry_open()
        except ValueError as error:
            self.fail('the start journaled inside its lease was abandoned after hc created it: ' + str(error))
        task, opened = context['task'], context['opened']
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertTrue(attempt['native_started'])
        self.assertNotIn('start_unknown', attempt)
        self.assertEqual(attempt['native_start']['state'], 'started')
        self.assertEqual(saved['quota_selection']['reservation'], context['reservation'])
        self.assertEqual(saved['quota_selection']['decision']['expires_at'], context['expires_at'])
        group = placement.read_registry(self.root)['groups'][opened['group_key']]
        self.assertEqual(group['state'], 'ready')
        self.assertNotIn('drift', group)
        member = next(m for m in group['members'] if m['allocation_id'] == opened['allocation_id'])
        self.assertEqual((member['state'], member['publication_state']), ('ready', 'done'))
        kinds = [item['kind'] for item in tasks.read_lineage_index(self.root, saved['origin'])['entries']]
        self.assertNotIn('ambiguous_start', kinds)
        self.assertEqual(kinds[-3:], ['allocation_intent', 'start_intent', 'start'])
        # The expired lease authorizes nothing beyond the start it already covered.
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            tasks.verify_current_selection(self.root, saved, allow_reserved=True)
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
                '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), self.root)
        renewed = self.renew_selection(task)
        self.assertEqual(renewed['selection']['reservation'], context['reservation'])
        bound = tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
            '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), self.root)['task']
        self.assertEqual(bound['attempts'][-1]['pane'], opened['pane'])

    def test_hc_lease_expiry_before_native_run_releases_the_member(self):
        import placement
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        from datetime import datetime as real_datetime, timedelta
        original_intent = placement.hc_intent_record
        class Clock(real_datetime):
            skew = 0
            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=cls.skew)
        def intent(*args, **kwargs):
            # The intent is journaled after the lease ended: no start was authorized.
            Clock.skew = 61
            return original_intent(*args, **kwargs)
        argv = ['worker-open', task, '--owner', self.owner, '--hc-session', 'fixture',
                '--launch-file', str(launch_file)]
        with patch.object(tasks, 'datetime', Clock), patch.object(placement, 'hc_intent_record', intent):
            with self.assertRaisesRegex(ValueError, 'lease expired'):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        self.assert_released_start(world, task)
        self.assert_reopens(world, task, argv)

    def assert_released_start(self, world, task):
        """The journaled intent is voided in the lineage and the member is back to 'reserved'."""
        import placement
        self.assertEqual(self.worker_runs(world, task), [])
        group = next(iter(placement.read_registry(self.root)['groups'].values()))
        self.assertEqual(group['members'], [])
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertEqual((attempt['placement']['state'], attempt['placement']['generation']), ('reserved', None))
        self.assertNotIn('hc_start_intent', attempt['placement'])
        self.assertNotIn('native_start', attempt)
        self.assertNotIn('start_unknown', attempt)
        entries = tasks.read_lineage_index(self.root, saved['origin'])['entries']
        intents = [e for e in entries if e['kind'] == 'start_intent']
        released = [e for e in entries if e['kind'] == 'start_intent_released']
        self.assertEqual([e['intent_receipt_sha256'] for e in released],
                         [e['intent_receipt_sha256'] for e in intents])
        self.assertTrue(released)
        self.assertTrue(placement.unstarted_reserved_placement(self.root, saved, attempt))
        self.assertTrue(placement.unstarted_hc_reservation(self.root, saved, attempt))

    def assert_reopens(self, world, task, argv):
        import placement
        self.renew_selection(task)
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        expected = ['claude', '--name', attempt['agent'], '--model', 'opus', '--effort', 'high',
                    '--append-system-prompt-file', str(self.home / '.agents/profiles/dev.claude.md'),
                    '--session-id', attempt['launch_plan']['native_session_id'], 'fixture prompt',
                    *attempt['launch_options']]
        patch.object(placement, 'native', self.hc_worker_native(world, dict(expected=expected, skew=[0]))).start()
        self.assertEqual(tasks.run(tasks.parser().parse_args(argv), self.root)['placement']['state'], 'ready')
        self.assertEqual(len(self.worker_runs(world, task)), 1)

    def hc_open_setup(self):
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        return world, task, ['worker-open', task, '--owner', self.owner, '--hc-session', 'fixture',
                             '--launch-file', str(launch_file)]

    def test_hc_lease_expiry_at_the_last_check_before_hc_run_releases_the_member(self):
        import placement
        from datetime import datetime as real_datetime, timedelta
        world, task, argv = self.hc_open_setup()
        original = placement.recheck_dispatch

        class Clock(real_datetime):
            skew = 0

            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=cls.skew)

        def recheck(*args):
            # Only the check inside Hc.run sees a saved start intent.
            if tasks.read_task(self.root, task)['attempts'][-1].get('native_start'):
                Clock.skew = 61
            return original(*args)

        with patch.object(tasks, 'datetime', Clock), patch.object(placement, 'recheck_dispatch', recheck):
            with self.assertRaisesRegex(ValueError, 'lease expired'):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        self.assert_released_start(world, task)
        self.assert_reopens(world, task, argv)

    def stuck_after_intent(self):
        """The 2026-12-20 record: intent file and journal written, neither saved record names them."""
        class Killed(BaseException):
            pass
        world, task, argv = self.hc_open_setup()
        original = tasks.advance_selection

        def advance(*args, **kwargs):
            if kwargs.get('pending_start'):
                raise Killed()
            return original(*args, **kwargs)

        with patch.object(tasks, 'advance_selection', advance):
            with self.assertRaises(Killed):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        evidence = self.root / task / 'settle-evidence.txt'
        evidence.write_text('checked')
        return world, task, argv, evidence

    def test_stuck_member_with_an_unsaved_start_intent_is_settled(self):
        world, task, argv, evidence = self.stuck_after_intent()
        saved = tasks.read_task(self.root, task)
        self.assertNotIn('native_start', saved['attempts'][-1])
        member = saved['attempts'][-1]['placement']
        intent = self.root / task / 'placement-1' / (member['allocation_id'] + '.intent.json')
        self.assertTrue(intent.exists())
        other = self.task('hc')
        with self.assertRaisesRegex(ValueError, 'ambiguous member creation intent'):
            self.open(other, 'hc')
        self.assertTrue(tasks.run(self.member_settle_args(task, evidence), self.root)['settled'])
        self.assertFalse(intent.exists())
        self.assert_released_start(world, task)
        self.assertEqual(self.open(other, 'hc')['placement']['state'], 'ready')
        self.assert_reopens(world, task, argv)

    def test_stuck_member_with_an_unsaved_start_intent_refuses_any_doubt(self):
        import placement
        world, task, _, evidence = self.stuck_after_intent()
        args = self.member_settle_args(task, evidence)
        pristine_task = copy.deepcopy(tasks.read_task(self.root, task))
        pristine = placement.read_registry(self.root)
        member = pristine_task['attempts'][-1]['placement']
        intent = self.root / task / 'placement-1' / (member['allocation_id'] + '.intent.json')
        index = tasks.read_lineage_index(self.root, pristine_task['origin'])

        journal = tasks.lineage_index_path(self.root, pristine_task['origin'])
        files = {path: path.read_bytes() for path in (intent, journal)}

        def restore():
            # A guard that lets one case through must not turn the later cases into errors.
            for path, data in files.items():
                path.write_bytes(data)
            intent.chmod(0o600)
            placement.save_registry(self.root, pristine)
            tasks.save_task(self.root, pristine_task)

        def refused(reason):
            try:
                with self.assertRaisesRegex(ValueError, reason):
                    tasks.run(args, self.root)
                self.assertEqual(placement.read_registry(self.root), pristine)
                self.assertEqual(journal.read_bytes(), files[journal])
            finally:
                restore()

        with self.subTest(case='task saved after the intent'):
            changed = copy.deepcopy(pristine_task)
            changed['lineage']['index_head'] = index['heads'][-1]
            tasks.save_task(self.root, changed)
            refused('may have happened')
        with self.subTest(case='changed intent file'):
            intent.write_bytes(files[intent] + b' ')
            refused('may have happened')
        with self.subTest(case='missing intent file'):
            intent.rename(intent.with_suffix('.aside'))
            refused('may have happened')
        for kind in ('ambiguous_start', 'start', 'start_intent'):
            with self.subTest(case='journal ' + kind):
                extra = dict(index['entries'][-1], kind=kind)
                forged = dict(index, entries=index['entries'] + [extra], heads=index['heads'] + ['f' * 64])
                with patch.object(tasks, 'read_lineage_index', lambda *a: forged):
                    refused('may have happened')
        for name, terminal in (('allocation label', dict(labels={'cos.allocation': member['allocation_id']})),
                               ('agent name', dict(labels={}, name=member['agent_name']))):
            with self.subTest(native=name):
                world.terminals['t99'] = world.terminal('t99', terminal.pop('labels'), state='finished', **terminal)
                try:
                    refused('native readback')
                finally:
                    del world.terminals['t99']
        # Positive control: the untouched record settles.
        self.assertTrue(tasks.run(args, self.root)['settled'])

    def interrupted_release(self, point):
        """A pre-`hc run` release that dies after its lineage release entry.

        The lease expires at the last check inside Hc.run, so both records already name the intent.
        """
        import placement
        from datetime import datetime as real_datetime, timedelta

        class Killed(BaseException):
            pass
        world, task, argv = self.hc_open_setup()
        original_recheck, original_save = placement.recheck_dispatch, placement.save_registry
        original_rename = Path.rename

        class Clock(real_datetime):
            skew = 0

            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=cls.skew)

        def recheck(*args):
            if tasks.read_task(self.root, task)['attempts'][-1].get('native_start'):
                Clock.skew = 61
            return original_recheck(*args)

        def released():
            origin = tasks.read_task(self.root, task)['origin']
            return any(e['kind'] == 'start_intent_released'
                       for e in tasks.read_lineage_index(self.root, origin)['entries'])

        def rename(path, target):
            if point == 'rename' and '.released-' in str(target):
                raise Killed()
            return original_rename(path, target)

        def save_registry(root, value):
            if point == 'save_registry' and released():
                raise Killed()
            return original_save(root, value)

        def release_member(member):
            raise Killed()

        with patch.object(tasks, 'datetime', Clock), patch.object(placement, 'recheck_dispatch', recheck), \
                patch.object(Path, 'rename', rename), patch.object(placement, 'save_registry', save_registry):
            with patch.object(placement, 'release_unstarted_member',
                              release_member if point == 'save_task' else placement.release_unstarted_member):
                with self.assertRaises(Killed):
                    tasks.run(tasks.parser().parse_args(argv), self.root)
        self.assertTrue(released())
        evidence = self.root / task / 'settle-evidence.txt'
        evidence.write_text('checked')
        return world, task, argv, evidence

    def assert_settles_and_reopens(self, world, task, argv, evidence):
        self.assertTrue(tasks.run(self.member_settle_args(task, evidence), self.root)['settled'])
        self.assert_released_start(world, task)
        entries = tasks.read_lineage_index(self.root, tasks.read_task(self.root, task)['origin'])['entries']
        self.assertEqual(len([e for e in entries if e['kind'] == 'start_intent_released']), 1)
        self.assert_reopens(world, task, argv)

    def test_release_interrupted_before_the_intent_file_is_renamed_is_settled(self):
        self.assert_settles_and_reopens(*self.interrupted_release('rename'))

    def test_release_interrupted_before_the_task_save_is_settled(self):
        self.assert_settles_and_reopens(*self.interrupted_release('save_task'))

    def test_release_interrupted_between_task_and_registry_saves_is_settled(self):
        self.assert_settles_and_reopens(*self.interrupted_release('save_registry'))

    def test_settlement_interrupted_before_the_rename_can_be_repeated(self):
        world, task, argv, evidence = self.stuck_after_intent()
        args = self.member_settle_args(task, evidence)
        with patch.object(Path, 'rename', side_effect=OSError('rename failed')):
            with self.assertRaisesRegex(OSError, 'rename failed'):
                tasks.run(args, self.root)
        self.assert_settles_and_reopens(world, task, argv, evidence)

    def test_interrupted_release_settlement_refuses_an_intent_the_release_does_not_cover(self):
        import placement
        world, task, _, evidence = self.interrupted_release('rename')
        args = self.member_settle_args(task, evidence)
        pristine_task = copy.deepcopy(tasks.read_task(self.root, task))
        pristine = placement.read_registry(self.root)
        member = pristine_task['attempts'][-1]['placement']
        intent = self.root / task / 'placement-1' / (member['allocation_id'] + '.intent.json')
        journal = tasks.lineage_index_path(self.root, pristine_task['origin'])
        files = {path: path.read_bytes() for path in (intent, journal)}

        def refused():
            try:
                with self.assertRaisesRegex(ValueError, 'may have happened'):
                    tasks.run(args, self.root)
            finally:
                for path, data in files.items():
                    path.write_bytes(data)
                intent.chmod(0o600)
                placement.save_registry(self.root, pristine)
                tasks.save_task(self.root, pristine_task)

        for name, change in (
                ('unknown native start', lambda a: a['native_start'].update(state='unknown')),
                ('other native start receipt', lambda a: a['native_start'].update(intent_receipt_sha256='a' * 64)),
                ('other saved intent', lambda a: a['placement']['hc_start_intent'].update(sha256='a' * 64))):
            with self.subTest(record=name):
                changed = copy.deepcopy(pristine_task)
                change(changed['attempts'][-1])
                tasks.save_task(self.root, changed)
                refused()
        with self.subTest(record='other registry intent'):
            changed = copy.deepcopy(pristine)
            next(iter(changed['groups'].values()))['members'][0]['hc_start_intent']['sha256'] = 'a' * 64
            placement.save_registry(self.root, changed)
            refused()
        with self.subTest(file='intent file that was not released'):
            intent.write_bytes(files[intent] + b' ')
            refused()
        index = tasks.read_lineage_index(self.root, pristine_task['origin'])
        for kind in ('start_intent', 'ambiguous_start', 'start'):
            with self.subTest(journal=kind):
                extra = dict(index['entries'][-1], kind=kind, intent_receipt_sha256='b' * 64)
                forged = dict(index, entries=index['entries'] + [extra], heads=index['heads'] + ['f' * 64])
                with patch.object(tasks, 'read_lineage_index', lambda *a: forged):
                    refused()
        # Positive control: the untouched record settles.
        self.assertTrue(tasks.run(args, self.root)['settled'])

    def test_hc_run_rejection_after_dispatch_stays_an_unknown_start(self):
        import placement
        world, task, argv = self.hc_open_setup()
        rejected = placement.NativeRejected('native command failed: spawn_failed')
        with patch.object(placement.Hc, 'create_member', side_effect=rejected):
            with self.assertRaisesRegex(ValueError, 'spawn_failed'):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertTrue(attempt.get('start_unknown'), 'a dispatched rejection was released')
        self.assertEqual(attempt['native_start']['state'], 'unknown')
        members = next(iter(placement.read_registry(self.root)['groups'].values()))['members']
        self.assertEqual([m['state'] for m in members], ['creating'])

    def test_hc_run_that_may_have_started_is_never_released_or_settled(self):
        import placement

        class Killed(BaseException):
            pass
        world, task, argv = self.hc_open_setup()
        with patch.object(placement.Hc, 'create_member', side_effect=Killed()):
            with self.assertRaises(Killed):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        evidence = self.root / task / 'settle-evidence.txt'
        evidence.write_text('checked')
        before = placement.read_registry(self.root), tasks.read_task(self.root, task)
        self.assertEqual(before[1]['attempts'][-1]['native_start']['state'], 'intent')
        with self.assertRaisesRegex(ValueError, 'may have happened'):
            tasks.run(self.member_settle_args(task, evidence), self.root)
        self.assertEqual((placement.read_registry(self.root), tasks.read_task(self.root, task)), before)

    def hc_open_interrupted_before_intent(self, failure=None):
        """auto-v1 hc worker-open that stops after the 'creating' member is saved and before its start intent.

        Without `failure` the 60 s selection lease expires there (2026-12-19); `failure` is raised
        instead, so a BaseException leaves the record a process that never rolled back would leave.
        """
        import placement
        from datetime import datetime as real_datetime, timedelta
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        original = placement.recheck_dispatch

        class Clock(real_datetime):
            skew = 0

            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=cls.skew)

        def recheck(*args):
            groups = placement.read_registry(self.root)['groups'].values()
            if any(m['state'] == 'creating' for g in groups for m in g['members']):
                if failure:
                    raise failure
                Clock.skew = 61
            return original(*args)

        argv = ['worker-open', task, '--owner', self.owner, '--hc-session', 'fixture',
                '--launch-file', str(launch_file)]
        expected = (type(failure), '') if failure else (ValueError, 'lease expired')
        with patch.object(tasks, 'datetime', Clock), patch.object(placement, 'recheck_dispatch', recheck):
            with self.assertRaisesRegex(*expected):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        return world, task, argv

    def worker_runs(self, world, task):
        return [c for c in world.calls if c[:2] == ['hc', 'run'] and any(task in arg for arg in c)]

    def test_hc_lease_expiry_before_start_intent_leaves_no_blocking_member(self):
        import placement
        world, task, argv = self.hc_open_interrupted_before_intent()
        group = next(iter(placement.read_registry(self.root)['groups'].values()))
        self.assertEqual(group['members'], [])
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertEqual((attempt['placement']['state'], attempt['placement']['generation']), ('reserved', None))
        self.assertTrue(placement.unstarted_reserved_placement(self.root, saved, attempt))
        other = self.task('hc')
        self.assertEqual(self.open(other, 'hc')['placement']['state'], 'ready')
        # The released task itself can be opened again after its selection is renewed.
        self.renew_selection(task)
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        expected = ['claude', '--name', attempt['agent'], '--model', 'opus', '--effort', 'high',
                    '--append-system-prompt-file', str(self.home / '.agents/profiles/dev.claude.md'),
                    '--session-id', attempt['launch_plan']['native_session_id'], 'fixture prompt',
                    *attempt['launch_options']]
        patch.object(placement, 'native', self.hc_worker_native(world, dict(expected=expected, skew=[0]))).start()
        self.assertEqual(tasks.run(tasks.parser().parse_args(argv), self.root)['placement']['state'], 'ready')

    def assert_released_before_intent(self, task):
        import placement
        group = next(iter(placement.read_registry(self.root)['groups'].values()))
        self.assertEqual(group['members'], [])
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertEqual((attempt['placement']['state'], attempt['placement']['generation']), ('reserved', None))
        self.assertTrue(placement.unstarted_reserved_placement(self.root, saved, attempt))

    def test_hc_open_releases_the_member_on_an_attribute_error_before_the_start_intent(self):
        # What a missing native symbol or clock constant raises (CLOCK_BOOTTIME on macOS).
        world, task, argv = self.hc_open_interrupted_before_intent(
            AttributeError("module 'time' has no attribute 'CLOCK_BOOTTIME'"))
        self.assert_released_before_intent(task)

    def test_hc_open_releases_the_member_on_a_struct_error_before_the_start_intent(self):
        import struct
        world, task, argv = self.hc_open_interrupted_before_intent(struct.error('unpack requires a buffer of 648 bytes'))
        self.assert_released_before_intent(task)

    def test_hc_open_releases_the_member_when_the_intent_clock_fails(self):
        import placement
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        argv = ['worker-open', task, '--owner', self.owner, '--hc-session', 'fixture', '--launch-file', str(launch_file)]
        # A procid failure leaves the clock as ValueError whatever ctypes or struct raised.
        clock = (patch.object(procid, '_call', side_effect=AttributeError('dlsym(RTLD_DEFAULT, mach_absolute_time)'))
                 if procid.darwin() else patch.object(procid.time, 'clock_gettime', side_effect=AttributeError('clock')))
        with clock, self.assertRaisesRegex(ValueError, 'process identity read failed: AttributeError'):
            tasks.run(tasks.parser().parse_args(argv), self.root)
        self.assertFalse(self.worker_runs(world, task))
        self.assert_released_before_intent(task)

    def test_hc_start_under_another_hc_core_is_refused_before_its_start_order_is_read(self):
        """A start the ledger bound to another hc core (another host: Linux CLOCK_BOOTTIME ticks, say)
        fails the target check; its start order, whose tick unit belongs to that host, is never compared."""
        import placement
        context = self.hc_lease_expiry_open(expire=False)
        task, world = context['task'], context['world']
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertTrue(placement.verify_started_attempt(self.root, saved, attempt))
        world.core = 'linux-host-core'
        with patch.object(placement, 'attest_live_process',
                          side_effect=AssertionError('start order read before the target check')):
            with self.assertRaisesRegex(ValueError, 'target'):
                placement.verify_started_attempt(self.root, saved, attempt)

    def test_every_hc_start_order_comparison_follows_a_target_check(self):
        import ast
        import inspect
        import placement
        tree = ast.parse(inspect.getsource(placement))
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        checked = 0
        for name in ('verify_pending_hc_start', 'attest_lost_hc_terminal', 'recover_hc_start', 'verify_hc_started_attempt'):
            nodes = list(ast.walk(functions[name]))
            orders = [node.lineno for node in nodes if isinstance(node, ast.Compare)
                      and any(isinstance(op, ast.LtE) for op in node.ops) and 'start_identity' in ast.unparse(node)]
            targets = [node.lineno for node in nodes if (isinstance(node, ast.Compare) and 'backend.target' in ast.unparse(node))
                       or (isinstance(node, ast.Call) and ast.unparse(node.func) == 'validate_binding')]
            with self.subTest(function=name):
                self.assertTrue(orders)
                self.assertTrue(targets and min(targets) < min(orders))
                checked += 1
        self.assertEqual(checked, 4)

    def member_settle_args(self, task, evidence):
        import placement
        member = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        return tasks.parser().parse_args(['group-settle', '--owner', self.owner, '--hc-session', 'fixture',
            '--group-key', member['group_key'], '--generation', '1', '--allocation-id', member['allocation_id'],
            '--evidence', str(evidence)])

    def stuck_member(self):
        class Killed(BaseException):
            pass
        world, task, _ = self.hc_open_interrupted_before_intent(Killed())
        evidence = self.root / task / 'settle-evidence.txt'
        evidence.write_text('checked')
        return world, task, evidence

    def test_stuck_member_of_cancelled_task_is_settled_after_native_readback(self):
        import placement
        world, task, evidence = self.stuck_member()
        saved = tasks.read_task(self.root, task)
        saved['state'] = 'cancelled'
        tasks.save_task(self.root, saved)
        other = self.task('hc')
        with self.assertRaisesRegex(ValueError, 'ambiguous member creation intent'):
            self.open(other, 'hc')
        calls = len(self.creates(world))
        try:
            result = tasks.run(self.member_settle_args(task, evidence), self.root)
        except SystemExit:
            self.fail('no controller command settles a stuck creating member')
        self.assertTrue(result['settled'])
        self.assertEqual(len(self.creates(world)), calls)
        saved = tasks.read_task(self.root, task)
        self.assertTrue(placement.unstarted_reserved_placement(self.root, saved, saved['attempts'][-1]))
        audit = json.loads(Path(result['rejected']['path']).read_text())
        self.assertEqual(audit['member']['state'], 'creating')
        self.assertEqual(self.open(other, 'hc')['placement']['state'], 'ready')
        self.assertEqual(self.worker_runs(world, task), [])

    def test_stuck_member_settle_refuses_any_possible_creation(self):
        import placement
        world, task, evidence = self.stuck_member()
        args = self.member_settle_args(task, evidence)
        pristine_task = copy.deepcopy(tasks.read_task(self.root, task))
        pristine = placement.read_registry(self.root)
        member = pristine_task['attempts'][-1]['placement']
        directory = self.root / task / 'placement-1'

        def refused(reason):
            before = placement.read_registry(self.root), tasks.read_task(self.root, task)
            try:
                with self.assertRaisesRegex(ValueError, reason):
                    tasks.run(args, self.root)
                self.assertEqual((placement.read_registry(self.root), tasks.read_task(self.root, task)), before)
            finally:
                # A guard that lets one case through must not turn the later cases into errors.
                placement.save_registry(self.root, before[0])
                tasks.save_task(self.root, before[1])

        for suffix in ('.json', '.intent.json', '.native.json', '.start.json', '.process.json'):
            with self.subTest(file=suffix):
                path = directory / (member['allocation_id'] + suffix)
                path.write_text('{}')
                try:
                    refused('may have happened')
                finally:
                    path.unlink(missing_ok=True)
        for name, change in (
                ('intent', lambda a: a['placement'].update(hc_start_intent={'sha256': 'a' * 64})),
                ('receipt', lambda a: a['placement'].update(creation_receipt='/x')),
                ('publication', lambda a: a['placement'].update(publication_state='started')),
                ('native start', lambda a: a.update(native_start={'state': 'intent'})),
                ('unknown start', lambda a: a.update(start_unknown=True))):
            with self.subTest(record=name):
                changed = copy.deepcopy(pristine_task)
                change(changed['attempts'][-1])
                tasks.save_task(self.root, changed)
                refused('may have happened')
                tasks.save_task(self.root, pristine_task)
        with self.subTest(record='registry member'):
            changed = copy.deepcopy(pristine)
            next(iter(changed['groups'].values()))['members'][0]['terminal_id'] = 't9'
            placement.save_registry(self.root, changed)
            refused('may have happened')
            placement.save_registry(self.root, pristine)
        for name, terminal in (('tab label', dict(labels={'herdr.tab': member['tab_id']})),
                               ('pane label', dict(labels={'herdr.pane': member['doc_pane']})),
                               ('agent name', dict(labels={}, name=member['agent_name']))):
            with self.subTest(native=name):
                world.terminals['t99'] = world.terminal('t99', terminal.pop('labels'), state='finished', **terminal)
                try:
                    refused('native readback')
                finally:
                    del world.terminals['t99']
        with self.subTest(native='lineage start intent'):
            entries = tasks.read_lineage_index(self.root, pristine_task['origin'])
            forged = dict(entries, entries=entries['entries'] + [{'kind': 'start_intent', 'task_id': task,
                          'attempt': 1, 'allocation_id': member['allocation_id']}])
            with patch.object(tasks, 'read_lineage_index', lambda *a: forged):
                refused('may have happened')
        with self.subTest(identity='generation'):
            args.generation = 2
            refused('exact ready target/generation')
            args.generation = 1
        with self.subTest(identity='evidence outside the ledger'):
            args.evidence = Path(__file__)
            refused('contained absolute')
            args.evidence = evidence
        # Positive control: the untouched record settles.
        self.assertTrue(tasks.run(args, self.root)['settled'])

    def herdr1_claude_open(self):
        """An auto-v1 herdr1 worker with its launch file, and a pane shell that really runs."""
        world = self.world('herdr1')
        task = self.auto_claude_task(route='herdr1')
        launch, path = self.agy_launch(task)
        self.agy_native(world, launch)
        return world, task, ['worker-open', task, '--owner', self.owner, '--herdr-session', 'fixture',
                             '--launch-file', str(path)]

    def member_creates(self, world):
        return [c for c in world.calls if c[3:5] == ['tab', 'create'] or c[:2] == ['hc', 'run']]

    def only_group(self):
        groups = list(tasks.placement.read_registry(self.root)['groups'].values())
        self.assertEqual(len(groups), 1)
        return groups[0]

    def succeeds(self, message, call):
        try:
            return call()
        except ValueError as error:
            self.fail(message + ': ' + str(error))

    def test_herdr1_reserved_allocation_renews_quota_and_pre_dispatch_failure_releases_creating(self):
        import placement
        from datetime import datetime as real_datetime, timedelta
        world, task, argv = self.herdr1_claude_open()
        opening = tasks.parser().parse_args(argv)
        with patch.object(placement, 'new_group', side_effect=ValueError('fixture group refusal')):
            with self.assertRaisesRegex(ValueError, 'fixture group refusal'):
                tasks.run(opening, self.root)
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        member = attempt['placement']
        self.assertEqual((member['state'], member['generation']), ('reserved', None))

        class Clock(real_datetime):
            skew = 61

            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=cls.skew)

        patch.object(tasks, 'datetime', Clock).start()
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            tasks.run(tasks.parser().parse_args(argv), self.root)
        # A trace of a creation keeps the renewal refused.
        stray = self.root / task / 'placement-1' / (member['allocation_id'] + '.json')
        stray.parent.mkdir(exist_ok=True)
        stray.write_text('{}')
        with self.assertRaises(ValueError):
            self.renew_selection(task)
        self.assertFalse(placement.unstarted_reserved_placement(self.root, saved, attempt))
        stray.unlink()
        renewed = self.succeeds('a reserved herdr1 allocation that never started blocked its renewal',
                                lambda: self.renew_selection(task))
        self.assertEqual(renewed['selection']['reservation'], {'attempt': 1, 'nonce': attempt['nonce']})
        self.assertTrue(placement.unstarted_reserved_placement(self.root, saved, attempt))

        # The lease ends at the last check before `tab create`: nothing was sent, so nothing stays 'creating'.
        original = placement.recheck_dispatch

        def recheck(*args):
            if any(m['state'] == 'creating' for g in placement.read_registry(self.root)['groups'].values()
                   for m in g['members']):
                Clock.skew = 200
            return original(*args)

        with patch.object(placement, 'recheck_dispatch', recheck):
            with self.assertRaisesRegex(ValueError, 'lease expired'):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        self.assertEqual(self.member_creates(world), [])
        group = self.only_group()
        self.assertEqual((group['state'], group['members']), ('ready', []))
        released = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        self.assertEqual((released['state'], released['generation'], released['allocation_id']),
                         ('reserved', None, member['allocation_id']))
        self.assertNotIn('workspace_id', released)
        self.succeeds('the released herdr1 allocation blocked its renewal', lambda: self.renew_selection(task))
        opened = self.succeeds('the released herdr1 allocation did not open again',
                               lambda: tasks.run(tasks.parser().parse_args(argv), self.root))['placement']
        self.assertEqual((opened['state'], opened['allocation_id']), ('ready', member['allocation_id']))
        self.assertEqual(len(self.member_creates(world)), 1)
        # A placed worker is not an unstarted reservation.
        saved = tasks.read_task(self.root, task)
        self.assertFalse(placement.unstarted_hc_reservation(self.root, saved, saved['attempts'][-1]))
        self.assertFalse(placement.unstarted_reserved_placement(self.root, saved, saved['attempts'][-1]))

    def test_pre_dispatch_refusal_releases_a_helper_on_both_routes(self):
        import placement
        for route in ('herdr1', 'hc'):
            with self.subTest(route=route):
                world, task, _ = self.fresh_worker('helper-refusal-' + route, route)
                world.proof = world.worker_proof
                backend = placement.Hc if route == 'hc' else placement.Herdr
                before = len(self.member_creates(world))
                with patch.object(backend, 'before_mutation', side_effect=ValueError('caller changed before dispatch')):
                    self.assertIn('caller changed', self.helper_call(task, route).get('refused', ''))
                self.assertEqual(len(self.member_creates(world)), before)
                self.assertEqual([m['role'] for m in self.only_group()['members']], ['worker'])
                helper = tasks.read_task(self.root, task)['attempts'][-1]['helpers'][0]['placement']
                self.assertEqual((helper['state'], helper['generation']), ('reserved', None))
                retried = self.helper_call(task, route)
                self.assertNotIn('refused', retried)
                self.assertEqual((retried['placement']['state'], retried['placement']['allocation_id']),
                                 ('ready', helper['allocation_id']))
                self.assertEqual(len(self.member_creates(world)), before + 1)

    def test_herdr1_create_without_an_answer_stays_creating(self):
        world = self.world()
        task = self.task()
        world.fail_after = 'tab'
        with self.assertRaisesRegex(ValueError, 'response lost'):
            self.open(task)
        self.assertEqual([m['state'] for m in self.only_group()['members']], ['creating'])

    ABANDONED = ('auto herdr1 worker', 'legacy herdr1 worker', 'herdr1 helper', 'hc helper')

    def abandoned_creation(self, case):
        """An open killed after its 'creating' member was saved and before any native call or answer.

        Returns the context a settlement needs; `retry` repeats the killed open.
        """
        import placement
        from types import SimpleNamespace

        class Killed(BaseException):
            pass
        patch.stopall()
        self.root = Path(self.tmp.name) / case.replace(' ', '-')
        self.root.mkdir(mode=0o700)
        route = 'hc' if case.startswith('hc') else 'herdr1'
        if case.endswith('helper'):
            world, task, _ = self.live_worker(route)
            extra = ['helper-open', task, '--owner', self.owner, '--hc-session' if route == 'hc' else '--herdr-session',
                     'fixture', '--attempt', '1', '--nonce', tasks.read_task(self.root, task)['attempts'][-1]['nonce'],
                     '--ordinal', '1']

            def retry():
                world.proof = world.worker_proof
                try:
                    return tasks.run(tasks.parser().parse_args(extra), self.root)['placement']
                finally:
                    world.proof = world.controller_proof
        elif case.startswith('auto'):
            world, task, argv = self.herdr1_claude_open()

            def retry():
                self.renew_selection(task)
                return tasks.run(tasks.parser().parse_args(argv), self.root)['placement']
        else:
            world = self.world(route)
            task = self.task(route)

            def retry():
                return self.open(task, route)['placement']
        with patch.object(placement.Hc if route == 'hc' else placement.Herdr, 'create_member', side_effect=Killed()):
            with self.assertRaises(Killed):
                retry()
        creating = [m for m in self.only_group()['members'] if m['state'] == 'creating']
        self.assertEqual([m['role'] for m in creating], [case.split()[-1]])
        evidence = self.root / task / 'settle-evidence.txt'
        evidence.write_text('checked')
        args = tasks.parser().parse_args(['group-settle', '--owner', self.owner,
            '--hc-session' if route == 'hc' else '--herdr-session', 'fixture', '--group-key', creating[0]['group_key'],
            '--generation', '1', '--allocation-id', creating[0]['allocation_id'], '--evidence', str(evidence)])
        return SimpleNamespace(route=route, world=world, task=task, retry=retry, member=creating[0], args=args)

    def age_creation(self, seconds=60):
        """Move the abandoned creation into the past, beyond the wait for a late native answer."""
        import placement
        registry = placement.read_registry(self.root)
        for group in registry['groups'].values():
            for member in group['members']:
                if member['state'] == 'creating' and 'creating_at' in member:
                    member['creating_at'] -= seconds
        placement.save_registry(self.root, registry)

    def abandoned_record(self, saved, case):
        attempt = saved['attempts'][-1]
        return attempt['helpers'][0] if case.endswith('helper') else attempt

    def test_group_settle_allocation_clears_abandoned_herdr1_and_helper_creating_member(self):
        for case in self.ABANDONED:
            with self.subTest(case=case):
                context = self.abandoned_creation(case)
                world, task = context.world, context.task
                other = self.task(context.route)
                with self.assertRaisesRegex(ValueError, 'ambiguous member creation intent'):
                    self.open(other, context.route)
                before = tasks.read_task(self.root, task)['attempts'][-1]
                creates = len(self.creates(world))
                self.age_creation()
                result = self.succeeds('no controller command settles an abandoned ' + case,
                                       lambda: tasks.run(context.args, self.root))
                self.assertEqual((result['settled'], result['allocation_id']), (True, context.member['allocation_id']))
                self.assertEqual(len(self.creates(world)), creates)
                self.assertNotIn(context.member['allocation_id'],
                                 [m['allocation_id'] for m in self.only_group()['members']])
                saved = tasks.read_task(self.root, task)
                released = self.abandoned_record(saved, case)['placement']
                self.assertEqual((released['state'], released['generation']), ('reserved', None))
                if case.endswith('helper'):
                    # The worker that opened the helper keeps its own record.
                    self.assertEqual({k: v for k, v in saved['attempts'][-1].items() if k != 'helpers'},
                                     {k: v for k, v in before.items() if k != 'helpers'})
                audit = json.loads(Path(result['rejected']['path']).read_text())
                self.assertEqual(audit['member']['state'], 'creating')
                self.assertEqual(self.succeeds('the group stayed blocked after the settlement',
                    lambda: self.open(other, context.route))['placement']['state'], 'ready')
                again = self.succeeds('the settled allocation did not open again', context.retry)
                self.assertEqual((again['state'], again['allocation_id']), ('ready', context.member['allocation_id']))

    def test_group_settle_refuses_a_herdr1_or_helper_creation_that_may_have_happened(self):
        import placement
        for case in self.ABANDONED:
            context = self.abandoned_creation(case)
            world, task, args, member = context.world, context.task, context.args, context.member
            directory = self.root / task / 'placement-1'
            helper = case.endswith('helper')

            def refused(reason):
                before = placement.read_registry(self.root), tasks.read_task(self.root, task)
                try:
                    with self.assertRaisesRegex(ValueError, reason):
                        tasks.run(args, self.root)
                    self.assertEqual((placement.read_registry(self.root), tasks.read_task(self.root, task)), before)
                finally:
                    # A guard that lets one case through must not turn the later cases into errors.
                    placement.save_registry(self.root, before[0])
                    tasks.save_task(self.root, before[1])

            with self.subTest(case=case, check='a late native answer may still land'):
                refused('late native creation')
            self.age_creation()
            pristine_task = copy.deepcopy(tasks.read_task(self.root, task))
            for suffix in ('.json', '.intent.json', '.native.json', '.start.json', '.process.json'):
                with self.subTest(case=case, file=suffix):
                    path = directory / (member['allocation_id'] + suffix)
                    path.parent.mkdir(exist_ok=True)
                    path.write_text('{}')
                    try:
                        refused('may have happened')
                    finally:
                        path.unlink()
            changes = [('receipt', lambda r: r['placement'].update(creation_receipt='/x')),
                       ('terminal', lambda r: r['placement'].update(terminal_id='t9')),
                       ('record pane', lambda r: r.update(pane='w9:p9'))]
            if not helper:
                changes += [('native start', lambda r: r.update(native_start={'state': 'intent'})),
                            ('started', lambda r: r.update(native_started=True)),
                            ('unknown start', lambda r: r.update(start_unknown=True))]
            for name, change in changes:
                with self.subTest(case=case, record=name):
                    changed = copy.deepcopy(pristine_task)
                    change(self.abandoned_record(changed, case))
                    tasks.save_task(self.root, changed)
                    refused('may have happened')
                    tasks.save_task(self.root, pristine_task)
            with self.subTest(case=case, record='allocation of another record'):
                changed = copy.deepcopy(pristine_task)
                self.abandoned_record(changed, case)['placement']['allocation_id'] = '0' * 32
                tasks.save_task(self.root, changed)
                refused('can be settled')
                tasks.save_task(self.root, pristine_task)
            with self.subTest(case=case, journal='start of this allocation'):
                index = tasks.read_lineage_index(self.root, pristine_task['origin'])
                forged = dict(index, entries=index['entries'] + [{'kind': 'start', 'task_id': task, 'attempt': 1,
                              'allocation_id': member['allocation_id']}], heads=index['heads'] + ['f' * 64])
                with patch.object(tasks, 'read_lineage_index', lambda *a: forged):
                    refused('may have happened')
            if context.route == 'hc':
                for name, terminal in (('allocation label', dict(labels={'cos.allocation': member['allocation_id']})),
                                       ('agent name', dict(labels={}, name=member['agent_name']))):
                    with self.subTest(case=case, native=name):
                        world.terminals['t99'] = world.terminal('t99', terminal.pop('labels'), state='finished', **terminal)
                        try:
                            refused('native readback')
                        finally:
                            del world.terminals['t99']
            else:
                # Without a receipt only the label and the place identify the tab, and the owner can rename or move it.
                for name, space, label, agent in (
                        ('labelled tab', member['workspace_id'], member['label'], None),
                        ('labelled tab moved to another space', 'w1', member['label'], None),
                        ('renamed tab in the worker space', member['workspace_id'], 'renamed', None),
                        ('agent name', 'w1', 'renamed', member['agent_name'])):
                    with self.subTest(case=case, native=name):
                        world.tabs[space].append(dict(tab_id=space + ':t99', label=label))
                        world.panes.append(dict(workspace_id=space, tab_id=space + ':t99', pane_id=space + ':p99',
                                                terminal_id='term99', agent=None, name=agent))
                        try:
                            refused('native readback')
                        finally:
                            world.tabs[space].pop()
                            world.panes.pop()
            with self.subTest(case=case, check='positive control'):
                if helper:
                    # The worker's own start says nothing about its helper, and the settlement keeps it.
                    begun = dict(native_started=True, native_start={'state': 'started'})
                    changed = copy.deepcopy(pristine_task)
                    changed['attempts'][-1].update(begun)
                    tasks.save_task(self.root, changed)
                    index = tasks.read_lineage_index(self.root, pristine_task['origin'])
                    worker = pristine_task['attempts'][-1]['placement']['allocation_id']
                    started = dict(index, entries=index['entries'] + [{'kind': 'start', 'task_id': task, 'attempt': 1,
                                   'allocation_id': worker}], heads=index['heads'] + ['f' * 64])
                    with patch.object(tasks, 'read_lineage_index', lambda *a: started):
                        self.assertTrue(self.succeeds('the start of the worker blocked its helper',
                                                      lambda: tasks.run(args, self.root))['settled'])
                    attempt = tasks.read_task(self.root, task)['attempts'][-1]
                    self.assertEqual({key: attempt.get(key) for key in begun}, begun)
                else:
                    self.assertTrue(self.succeeds('the untouched record did not settle',
                                                  lambda: tasks.run(args, self.root))['settled'])

    def test_group_settle_refuses_a_legacy_hc_worker(self):
        import placement

        class Killed(BaseException):
            pass
        self.world('hc')
        task = self.task('hc')
        with patch.object(placement.Hc, 'create_member', side_effect=Killed()):
            with self.assertRaises(Killed):
                self.open(task, 'hc')
        self.age_creation()
        evidence = self.root / task / 'settle-evidence.txt'
        evidence.write_text('checked')
        with self.assertRaisesRegex(ValueError, 'can be settled'):
            tasks.run(self.member_settle_args(task, evidence), self.root)
        self.assertEqual([m['state'] for m in self.only_group()['members']], ['creating'])

    def test_hc_observe_accepts_checkout_subdirectory_and_refuses_outside_cwd(self):
        from datetime import timezone
        context = self.hc_lease_expiry_open(expire=False)
        task, opened = context['task'], context['opened']
        tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner,
            '--pane', opened['pane'], '--terminal-id', opened['terminal_id']]), self.root)
        session = tasks.read_task(self.root, task)['attempts'][-1]['launch_plan']['native_session_id']
        project = re.sub(r'[^A-Za-z0-9-]', '-', str(self.repo))
        native_log = self.home / '.claude' / 'projects' / project / (session + '.jsonl')
        native_log.parent.mkdir(parents=True)
        (self.repo / 'scripts').mkdir()
        (self.home / 'elsewhere').mkdir()
        now = tasks.datetime.now(timezone.utc).isoformat()
        def write_log(later_cwd):
            rows = [{'type': 'user', 'sessionId': session, 'cwd': str(self.repo), 'timestamp': now,
                     'message': {'content': 'fixture prompt'}},
                    {'type': 'assistant', 'sessionId': session, 'cwd': later_cwd, 'timestamp': now,
                     'effort': 'high', 'message': {'model': 'opus'}}]
            native_log.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        observe = tasks.parser().parse_args(['observe', task, '--owner', self.owner,
            '--transcript', str(native_log), '--launch-prompt', 'fixture prompt'])
        write_log(str(self.home / 'elsewhere'))
        with self.assertRaisesRegex(ValueError, 'cwd differs from frozen cwd'):
            tasks.run(observe, self.root)
        self.assertIsNone(tasks.read_task(self.root, task)['attempts'][-1]['observed_model'])
        write_log(str(self.repo / 'scripts'))
        try:
            observed = tasks.run(observe, self.root)
        except ValueError as error:
            self.fail('a transcript that moved into a checkout subdirectory was refused: ' + str(error))
        self.assertEqual(observed['observed'], {'model': 'opus', 'effort': 'high'})

    def reserved_hc_allocation(self):
        """2026-12-08 bb71091f: the allocation was reserved and journaled, then the group check refused."""
        import placement
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        context = dict(world=world, task=task, skew=[0],
            reservation={'attempt': attempt['number'], 'nonce': attempt['nonce']},
            expected=['claude', '--name', attempt['agent'], '--model', 'opus', '--effort', 'high',
            '--append-system-prompt-file', str(self.home / '.agents/profiles/dev.claude.md'),
            '--session-id', attempt['launch_plan']['native_session_id'], 'fixture prompt',
                    *attempt['launch_options']])
        context['args'] = tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                                                    '--hc-session', 'fixture', '--launch-file', str(launch_file)])
        with patch.object(placement, 'new_group', side_effect=ValueError('fixture group refusal')):
            with self.assertRaisesRegex(ValueError, 'fixture group refusal'):
                tasks.run(context['args'], self.root)
        saved = tasks.read_task(self.root, task)
        context['saved'] = saved
        context['member'] = member = saved['attempts'][-1]['placement']
        self.assertEqual((member['state'], member['generation']), ('reserved', None))
        return context

    def test_hc_reserved_allocation_without_group_renews_its_selection(self):
        import placement
        from datetime import datetime as real_datetime, timedelta
        context = self.reserved_hc_allocation()
        world, task, args = context['world'], context['task'], context['args']
        saved, member, reservation = context['saved'], context['member'], context['reservation']
        class Clock(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=61)
        patch.object(tasks, 'datetime', Clock).start()
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            tasks.run(args, self.root)
        try:
            renewed = self.renew_selection(task)
        except ValueError as error:
            self.fail('a reserved hc allocation that never started blocked its renewal: ' + str(error))
        self.assertEqual(renewed['selection']['reservation'], reservation)
        self.assertTrue(placement.unstarted_hc_reservation(self.root, tasks.read_task(self.root, task),
                                                           saved['attempts'][-1]))
        with patch.object(placement, 'native', self.hc_worker_native(world, context)):
            opened = tasks.run(args, self.root)['placement']
        self.assertEqual(opened['allocation_id'], member['allocation_id'])
        saved = tasks.read_task(self.root, task)
        self.assertTrue(saved['attempts'][-1]['native_started'])
        self.assertFalse(placement.unstarted_hc_reservation(self.root, saved, saved['attempts'][-1]))
        kinds = [item['kind'] for item in tasks.read_lineage_index(self.root, saved['origin'])['entries']]
        self.assertEqual(kinds.count('allocation_intent'), 1)

    def test_hc_started_worker_survives_a_native_update_of_its_program(self):
        import placement
        import shutil
        context = self.hc_lease_expiry_open(expire=False)
        task, opened, world = context['task'], context['opened'], context['world']
        def verify():
            saved = tasks.read_task(self.root, task)
            return placement.verify_started_attempt(self.root, saved, saved['attempts'][-1])
        self.assertTrue(verify())
        # 2026-12-08 08:14: the installer re-pointed `claude` while workers still ran the old binary.
        # Keep the copy's file name: a multi-call coreutils `sleep` (CI runners) dispatches on it.
        updated = self.home / 'versions' / 'next' / NATIVE.name
        updated.parent.mkdir(parents=True)
        shutil.copy2(NATIVE, updated)
        link = self.home / 'bin' / 'claude'
        link.unlink()
        link.symlink_to(updated)
        try:
            self.assertTrue(verify())
            renewed = self.renew_selection(task)
            self.assertEqual(renewed['selection']['context']['plans']['claude']['native_executable'], str(updated))
            self.assertTrue(verify())
        except ValueError as error:
            self.fail('a native update after the start refused the running worker: ' + str(error))
        # The worker process must still run the binary its start receipt proved.
        newer = subprocess.Popen([str(updated), '60'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(newer.wait)
        self.addCleanup(newer.terminate)
        time.sleep(.05)
        terminal = world.terminals[opened['pane']]
        original = copy.deepcopy(terminal['foreground'])
        terminal['foreground'] = {'pid': newer.pid, 'argv': list(context['expected'])}
        with self.assertRaisesRegex(ValueError, 'executable differs from the prepared binary'):
            verify()
        # Another program name keeps the exact resolution check.
        terminal['foreground'] = {'pid': original['pid'], 'argv': ['sleep', *context['expected'][1:]]}
        with self.assertRaisesRegex(ValueError, 'native foreground executable differs from the frozen recipe'):
            verify()
        terminal['foreground'] = original
        self.assertTrue(verify())
        # A selection naming neither the started binary nor the current one is refused.
        forged = tasks.read_task(self.root, task)
        forged['quota_selection']['context']['plans']['claude']['native_executable'] = str(self.home / 'foreign')
        with self.assertRaisesRegex(ValueError, 'hc native executable identity changed'):
            placement.verify_started_attempt(self.root, forged, forged['attempts'][-1])

    def unpublished_t52_state(self):
        """Reproduce the stopped 2026-12-08 ledger: unknown start, lost reservation, displaced group."""
        import placement
        from types import SimpleNamespace
        context = self.hc_lease_expiry_open(base_lease=True)
        self.assertIn('selection transition lease expired', context['error'])
        task = context['task']
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertTrue(attempt['start_unknown'])
        self.assertNotIn('quota_selection', saved)
        self.assertEqual(attempt['placement']['publication_state'], 'not-started')
        backend = placement.adapter(self.owner, SimpleNamespace(hc_session='fixture', herdr_session=None, machine=None))
        registry = placement.read_registry(self.root)
        group = registry['groups'][attempt['placement']['group_key']]
        try:
            state = placement.reconcile_group(self.root, registry, group, backend, backend.inventory())
        except ValueError as error:
            self.fail('an unpublished start displaced its whole group: ' + str(error))
        self.assertEqual(state, 'ready')
        self.assertEqual(placement.read_registry(self.root)['groups'][group['key']]['state'], 'ready')
        # The next worker-open on the base code then displaced the whole group.
        def former_rule(backend, member, item):
            return item.get('workspace_id') != member['workspace_id']
        with patch.object(placement, 'relocated', former_rule):
            with self.assertRaisesRegex(ValueError, 'live member was moved'):
                placement.reconcile_group(self.root, registry, group, backend, backend.inventory())
        group = placement.read_registry(self.root)['groups'][group['key']]
        self.assertEqual(group['drift'], {'allocation_id': attempt['placement']['allocation_id'],
                                          'pane': context['pane'], 'workspace_id': None, 'tab_id': None})
        context.update(group_key=group['key'], allocation=attempt['placement']['allocation_id'])
        return context

    def test_unpublished_hc_start_does_not_displace_its_group(self):
        self.unpublished_t52_state()

    def recover(self, task):
        return tasks.run(tasks.parser().parse_args(['recover-start', task, '--owner', self.owner]), self.root)

    def test_hc_start_recovery_publishes_idle_worker_with_receipts(self):
        import placement
        context = self.unpublished_t52_state()
        task, world, pane = context['task'], context['world'], context['pane']
        terminal = world.terminals[pane]
        tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'needs-user',
            '--note', 'fixture start stopped']), self.root)
        # The controller re-registered the same request without a reservation (17:38:59).
        self.assertIsNone(self.renew_selection(task)['selection'].get('reservation'))
        terminal['status'] = {'state': 'blocked'}
        with self.assertRaisesRegex(ValueError, 'idle, done or working'):
            self.recover(task)
        terminal['status'] = {'state': 'done'}
        saved = tasks.read_task(self.root, task)
        member = saved['attempts'][-1]['placement']
        intent_path = Path(member['hc_start_intent']['path'])
        intent_raw = intent_path.read_bytes()
        intent_path.write_bytes(intent_raw.replace(b'{', b'{"forged": true, ', 1))
        with self.assertRaisesRegex(ValueError, 'start intent changed'):
            self.recover(task)
        intent_path.write_bytes(intent_raw)
        registry_path = self.root / 'worker-spaces.json'
        registry_raw = registry_path.read_bytes()
        registry = json.loads(registry_raw)
        registered = next(m for m in registry['groups'][context['group_key']]['members']
                          if m['allocation_id'] == context['allocation'])
        registered['label'] = 'foreign-label'
        registry_path.write_text(json.dumps(registry))
        with self.assertRaisesRegex(ValueError, 'differs from its registry receipt'):
            self.recover(task)
        registry = json.loads(registry_raw)
        registry['groups'][context['group_key']]['drift']['allocation_id'] = '0' * 32
        registry_path.write_text(json.dumps(registry))
        with self.assertRaisesRegex(ValueError, 'not this unpublished allocation'):
            self.recover(task)
        registry_path.write_bytes(registry_raw)
        terminal['foreground']['argv'] = context['expected'] + ['--print']
        with self.assertRaisesRegex(ValueError, 'argv differs'):
            self.recover(task)
        terminal['foreground'] = {'pid': context['early'].pid, 'argv': list(context['expected'])}
        with self.assertRaisesRegex(ValueError, 'predates its start intent'):
            self.recover(task)
        terminal['foreground'] = {'pid': context['process'].pid, 'argv': list(context['expected'])}
        self.assertEqual([call for call in world.calls if call[:2] == ['rpc', 'doc.set']
                          and pane in json.dumps(call[2])], [])
        result = self.recover(task)
        recovery = result['recovery']
        self.assertEqual((recovery['outcome'], recovery['group_state']), ('started', 'ready'))
        self.assertTrue(recovery['reservation_restored'])
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertTrue(attempt['native_started'])
        self.assertNotIn('start_unknown', attempt)
        self.assertEqual(attempt['native_start']['state'], 'started')
        self.assertEqual(saved['quota_selection']['reservation'], context['reservation'])
        receipt = json.loads(Path(recovery['receipt']).read_text())
        self.assertEqual(hashlib.sha256(Path(recovery['receipt']).read_bytes()).hexdigest(), recovery['receipt_sha256'])
        self.assertEqual(receipt['prior_group']['state'], 'displaced')
        group = placement.read_registry(self.root)['groups'][context['group_key']]
        self.assertEqual(group['state'], 'ready')
        self.assertNotIn('drift', group)
        registered = next(m for m in group['members'] if m['allocation_id'] == context['allocation'])
        self.assertEqual(registered, attempt['placement'])
        self.assertEqual((registered['state'], registered['publication_state']), ('ready', 'done'))
        kinds = [item['kind'] for item in tasks.read_lineage_index(self.root, saved['origin'])['entries']]
        self.assertEqual(kinds[-4:], ['allocation_intent', 'start_intent', 'ambiguous_start', 'start'])
        self.assertTrue(placement.verify_started_attempt(self.root, saved, attempt))
        with self.assertRaisesRegex(ValueError, 'without a start receipt'):
            self.recover(task)
        # The documented follow-up (hc-route.md): update, then observe, with no renewal and no
        # `bind`; the attempt keeps the pane worker-open recorded. The lease has long expired.
        from datetime import datetime as real_datetime, timedelta, timezone
        class Later(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime.now(tz) + timedelta(seconds=600)
        patch.object(tasks, 'datetime', Later).start()
        tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'running',
            '--note', 'fixture recovered start', '--evidence', recovery['receipt']]), self.root)
        self.assertEqual(tasks.read_task(self.root, task)['attempts'][-1]['placement']['pane'], pane)
        session = attempt['launch_plan']['native_session_id']
        native_log = self.home / '.claude' / 'projects' / re.sub(r'[^A-Za-z0-9-]', '-', str(self.repo)) / (session + '.jsonl')
        native_log.parent.mkdir(parents=True)
        written = tasks.datetime.now(timezone.utc).isoformat()
        native_log.write_text(''.join(json.dumps(row) + '\n' for row in [
            {'type': 'user', 'sessionId': session, 'cwd': str(self.repo), 'timestamp': written,
             'message': {'content': 'fixture prompt'}},
            {'type': 'assistant', 'sessionId': session, 'cwd': str(self.repo), 'timestamp': written,
             'effort': 'high', 'message': {'model': 'opus'}}]))
        try:
            observed = tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                '--transcript', str(native_log), '--launch-prompt', 'fixture prompt']), self.root)
        except ValueError as error:
            self.fail('observe after a live recovery needed more than the documented steps: ' + str(error))
        self.assertEqual(observed['observed'], {'model': 'opus', 'effort': 'high'})

    def test_hc_start_recovery_releases_group_of_finished_terminal_only(self):
        import placement
        context = self.unpublished_t52_state()
        task, world, pane = context['task'], context['world'], context['pane']
        context['process'].terminate()
        context['process'].wait()
        world.terminals[pane]['state'] = 'finished'
        world.terminals[pane]['created_ms'] += 1
        with self.assertRaisesRegex(ValueError, 'identity'):
            self.recover(task)
        world.terminals[pane]['created_ms'] -= 1
        result = self.recover(task)
        self.assertEqual((result['recovery']['outcome'], result['recovery']['group_state']), ('finished', 'ready'))
        saved = result['task']
        self.assertEqual(saved['state'], 'needs-user')
        self.assertTrue(saved['attempts'][-1]['start_unknown'])
        self.assertFalse(saved['attempts'][-1].get('native_started', False))
        group = placement.read_registry(self.root)['groups'][context['group_key']]
        self.assertEqual(group['state'], 'ready')
        self.assertEqual([call for call in world.calls if call[:2] == ['rpc', 'doc.set']
                          and pane in json.dumps(call[2])], [])

    def assert_refused(self, pattern, call):
        """Fail, never error, unless `call` is refused with a message matching `pattern`.

        A removed gate often lets a later check refuse with another message, or lets the call
        through; both must read as a test failure so the mutation harness counts the kill.
        """
        try:
            call()
        except Exception as error:
            self.assertRegex(str(error), pattern)
        else:
            self.fail('accepted; expected a refusal matching ' + repr(pattern))

    def test_expired_lease_covers_only_the_start_it_journaled(self):
        from datetime import datetime as real_datetime, timezone
        token, issued = 'fixture-intent-token', 1_800_000_000
        def at(seconds):
            return real_datetime.fromtimestamp(issued + seconds, timezone.utc).isoformat()
        base = {'attempts': [{'number': 2, 'nonce': 'a' * 16, 'native_started': False,
                              'placement': {'state': 'started', 'creation_receipt': '/fixture/creation.json'},
                              'native_start': {'state': 'intent', 'selection_source_sha256': 's' * 64,
                                               'intent_token_sha256': hashlib.sha256(token.encode()).hexdigest(),
                                               'intent_at': at(5)}}],
                'quota_selection': {'reservation': {'attempt': 2, 'nonce': 'a' * 16}, 'source': {'sha256': 's' * 64}}}
        lease = {'issued_at': issued, 'expires_at': issued + 60}
        def consumed(change=None, pending=token, started=False):
            task = copy.deepcopy(base)
            if change:
                change(task, task['attempts'][-1])
            return tasks.start_consumed_lease(task, lease, pending_start=pending, started=started)
        self.assertTrue(consumed())
        # The registered selection must still reserve this attempt from the same request.
        self.assertFalse(consumed(lambda task, attempt: task['quota_selection'].update(
            reservation={'attempt': 1, 'nonce': 'a' * 16})))
        self.assertFalse(consumed(lambda task, attempt: task['quota_selection'].update(
            reservation={'attempt': 2, 'nonce': 'b' * 16})))
        self.assertFalse(consumed(lambda task, attempt: task['quota_selection'].update(reservation=None)))
        self.assertFalse(consumed(lambda task, attempt: task['quota_selection'].update(source={'sha256': 'f' * 64})))
        # Only the caller holding the journaled intent token continues the start.
        self.assertFalse(consumed(pending='another-token'))
        self.assertFalse(consumed(pending=None))
        # The intent must have been journaled while the lease was valid.
        self.assertTrue(consumed(lambda task, attempt: attempt['native_start'].update(intent_at=at(0))))
        self.assertTrue(consumed(lambda task, attempt: attempt['native_start'].update(intent_at=at(59))))
        self.assertFalse(consumed(lambda task, attempt: attempt['native_start'].update(intent_at=at(-1))))
        self.assertFalse(consumed(lambda task, attempt: attempt['native_start'].update(intent_at=at(60))))
        self.assertFalse(consumed(lambda task, attempt: attempt['native_start'].update(intent_at=at(5)[:-6])))
        # No creation receipt: the expired lease cannot authorize `hc run`.
        self.assertFalse(consumed(lambda task, attempt: attempt['placement'].update(state='reserved')))
        self.assertFalse(consumed(lambda task, attempt: attempt['placement'].pop('creation_receipt')))
        # A receipted start continues only through the post-start transition (`started`).
        def receipted(task, attempt):
            attempt['native_start']['state'] = 'started'
            attempt['native_started'] = True
        self.assertTrue(consumed(receipted, pending=None, started=True))
        self.assertFalse(consumed(receipted, pending=None))

    def test_expired_lease_fallback_keeps_the_sixty_second_cap(self):
        self.world('hc')
        task = self.auto_claude_task(route='hc')
        saved = tasks.read_task(self.root, task)
        now = int(time.time())
        def lease(issued, expires):
            record = copy.deepcopy(saved)
            record['quota_selection']['decision'].update(issued_at=issued, expires_at=expires)
            return record
        # Even a consumed start cannot stretch a lease that was longer than 60 s.
        with patch.object(tasks, 'start_consumed_lease', lambda *args, **kwargs: True):
            self.assert_refused('lease expired or is invalid', lambda: tasks.verify_current_selection(
                self.root, lease(now - 300, now - 100), allow_reserved=True))
            self.assert_refused('lease expired or is invalid', lambda: tasks.verify_current_selection(
                self.root, lease(now + 30, now + 60), allow_reserved=True))
            try:
                tasks.verify_current_selection(self.root, lease(now - 100, now - 40), allow_reserved=True)
            except ValueError as error:
                self.assertNotRegex(str(error), 'lease expired')
        with patch.object(tasks, 'start_consumed_lease', lambda *args, **kwargs: False):
            self.assert_refused('lease expired or is invalid', lambda: tasks.verify_current_selection(
                self.root, lease(now - 100, now - 40), allow_reserved=True))

    def test_hc_reserved_allocation_renewal_requires_its_unstarted_proof(self):
        import placement
        context = self.reserved_hc_allocation()
        task, saved, member = context['task'], context['saved'], context['member']
        attempt = saved['attempts'][-1]
        self.assertTrue(placement.unstarted_hc_reservation(self.root, saved, attempt))
        # The lineage must hold exactly this attempt's allocation intent.
        self.assertFalse(placement.unstarted_hc_reservation(self.root, saved, dict(attempt, nonce='f' * 16)))
        self.assertFalse(placement.unstarted_hc_reservation(
            self.root, saved, dict(attempt, placement=dict(member, allocation_id='0' * 32))))
        # Any trace of a native start falls back to the allocated-shell check, which an hc
        # allocation cannot pass: renewal is refused.
        directory = self.root / task / ('placement-' + str(attempt['number']))
        directory.mkdir(exist_ok=True)
        stray = directory / (member['allocation_id'] + '.intent.json')
        stray.write_text('{}')
        self.assertFalse(placement.unstarted_hc_reservation(self.root, saved, attempt))
        self.assert_refused('local Herdr1 placement', lambda: self.renew_selection(task))
        stray.unlink()
        self.assertEqual(self.renew_selection(task)['selection']['reservation'], context['reservation'])

    def test_only_an_hc_terminal_without_any_place_is_not_relocated(self):
        import placement
        hc, herdr = object.__new__(placement.Hc), object.__new__(placement.Herdr)
        member = {'workspace_id': 'space', 'tab_id': 'tab'}
        self.assertFalse(placement.relocated(hc, member, {'workspace_id': None, 'tab_id': None}))
        self.assertFalse(placement.relocated(hc, member, {'workspace_id': 'space', 'tab_id': 'tab'}))
        self.assertTrue(placement.relocated(herdr, member, {'workspace_id': None, 'tab_id': None}))
        for place in [('space', None), (None, 'tab'), ('w9', 'tab'), ('space', 'w9:t1'), ('w9', None), (None, 'w9:t1')]:
            self.assertTrue(placement.relocated(hc, member, dict(zip(('workspace_id', 'tab_id'), place))), place)

    def recovery_ready_state(self):
        """The stopped t52 ledger after the owner marked it needs-user and re-registered the request."""
        context = self.unpublished_t52_state()
        task = context['task']
        tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'needs-user',
            '--note', 'fixture start stopped']), self.root)
        self.assertIsNone(self.renew_selection(task)['selection'].get('reservation'))
        context['world'].terminals[context['pane']]['status'] = {'state': 'done'}
        saved = tasks.read_task(self.root, task)
        context.update(saved=saved, registry_raw=(self.root / 'worker-spaces.json').read_bytes(),
                       directory=self.root / task / ('placement-' + str(saved['attempts'][-1]['number'])))
        return context

    def recovery_writes(self, context):
        """Document writes naming the recovered pane, and whether its start receipt exists."""
        pane = context['pane']
        sets = [call for call in context['world'].calls if call[:2] == ['rpc', 'doc.set'] and pane in json.dumps(call[2])]
        return len(sets), (context['directory'] / (context['allocation'] + '.start.json')).exists()

    def assert_recovery_refused(self, context, pattern, call=None):
        before = self.recovery_writes(context)
        self.assert_refused(pattern, call or (lambda: self.recover(context['task'])))
        self.assertEqual(self.recovery_writes(context), before)
        attempt = tasks.read_task(self.root, context['task'])['attempts'][-1]
        self.assertFalse(attempt.get('native_started', False))

    def test_hc_start_recovery_refuses_forged_scope_or_journal(self):
        import placement
        context = self.recovery_ready_state()
        task, original, registry_raw = context['task'], context['saved'], context['registry_raw']
        registry_path = self.root / 'worker-spaces.json'
        def direct():
            return placement.recover_hc_start(self.root, tasks.read_task(self.root, task))
        def ledger(edit):
            record = copy.deepcopy(original)
            edit(record, record['attempts'][-1])
            tasks.save_task(self.root, record)
        def registry(edit):
            document = json.loads(registry_raw)
            group = document['groups'][context['group_key']]
            edit(group, next(m for m in group['members'] if m['allocation_id'] == context['allocation']))
            registry_path.write_text(json.dumps(document))
        def restore():
            tasks.save_task(self.root, original)
            registry_path.write_bytes(registry_raw)
        cases = [
            ('starting, running or needs-user', lambda: ledger(lambda task, attempt: task.update(state='reviewing'))),
            ('journaled start intent', lambda: ledger(lambda task, attempt: attempt.pop('start_unknown'))),
            ('different placement drift', lambda: ledger(lambda task, attempt: attempt.update(placement_drift={
                'allocation_id': '0' * 32, 'pane': 't99', 'workspace_id': None, 'tab_id': None}))),
            ('current, unreconciled generation', lambda: registry(lambda group, member: group.update(
                reconciliation={'state': 'pending'}))),
            ('current, unreconciled generation', lambda: registry(lambda group, member: group.update(
                generation=group['generation'] + 1))),
            ('differs from its registry receipt', lambda: ledger(lambda task, attempt: attempt['placement'].update(
                publication_state='done'))),
        ]
        for pattern, perturb in cases:
            perturb()
            self.assert_recovery_refused(context, pattern, direct)
            restore()
        # A rewritten launch file is not the frozen recipe the allocation was bound to.
        launch_path = Path(original['attempts'][-1]['placement']['launch_binding']['path'])
        launch_raw = launch_path.read_bytes()
        launch_path.write_text(json.dumps(json.loads(launch_raw), indent=2))
        self.assert_recovery_refused(context, 'recovery launch binding changed', direct)
        launch_path.write_bytes(launch_raw)
        # A re-hashed intent naming another scope is refused, even when the attempt, the registry
        # and the journal all carry its new hash.
        real_index = tasks.read_lineage_index
        reference = original['attempts'][-1]['placement']['hc_start_intent']
        intent_path, intent_raw = Path(reference['path']), Path(reference['path']).read_bytes()
        for key, value in [('owner_epoch', 'forged-epoch'), ('nonce', 'f' * 16), ('recipe_sha256', '0' * 64),
                           ('labels', {'cos.allocation': '0' * 32})]:
            forged = json.loads(intent_raw)
            forged[key] = value
            raw = json.dumps(forged).encode()
            intent_path.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            def rehash(task, attempt):
                attempt['placement']['hc_start_intent']['sha256'] = digest
                attempt['native_start']['intent_receipt_sha256'] = digest
            ledger(rehash)
            registry(lambda group, member: member['hc_start_intent'].update(sha256=digest))
            def rehashed(root, origin):
                index = real_index(root, origin)
                for entry in index['entries']:
                    if entry.get('kind') == 'start_intent' and entry.get('allocation_id') == context['allocation']:
                        entry['intent_receipt_sha256'] = digest
                return index
            with patch.object(tasks, 'read_lineage_index', rehashed):
                self.assert_recovery_refused(context, 'recovery start intent scope changed', direct)
            restore()
            intent_path.write_bytes(intent_raw)
        # The allocation intent must precede the start intent in the lineage journal.
        def reordered(root, origin):
            index = real_index(root, origin)
            entries = index['entries']
            ours = [i for i, entry in enumerate(entries) if entry.get('allocation_id') == context['allocation']]
            kinds = [entries[i]['kind'] for i in ours]
            allocation = entries.pop(ours[kinds.index('allocation_intent')])
            entries.insert(ours[kinds.index('start_intent')], allocation)
            return index
        with patch.object(tasks, 'read_lineage_index', reordered):
            kinds = [entry['kind'] for entry in tasks.read_lineage_index(self.root, original['origin'])['entries']
                     if entry.get('allocation_id') == context['allocation']]
            self.assertEqual(kinds, ['start_intent', 'allocation_intent', 'ambiguous_start'])
            self.assert_recovery_refused(context, 'no ordered allocation and intent journal', direct)
        # Positive control: the unchanged ledger recovers, and a reservation that belongs to
        # another attempt is never taken over.
        foreign = {'attempt': 9, 'nonce': 'b' * 16}
        ledger(lambda task, attempt: task['quota_selection'].update(reservation=foreign))
        recovery = self.recover(task)['recovery']
        self.assertEqual(recovery['outcome'], 'started')
        self.assertFalse(recovery['reservation_restored'])
        self.assertEqual(tasks.read_task(self.root, task)['quota_selection']['reservation'], foreign)

    def test_hc_start_recovery_refuses_controller_space_and_listed_or_published_finished_terminal(self):
        import placement
        context = self.recovery_ready_state()
        task, world, pane = context['task'], context['world'], context['pane']
        registry_path = self.root / 'worker-spaces.json'
        space = placement.read_registry(self.root)['groups'][context['group_key']]['workspace_id']
        # A group in the controller's own space is refused before any process readback.
        world.terminals['t1']['labels'] = {'herdr.space': space}
        with patch.object(placement, 'attest_live_process', wraps=placement.attest_live_process) as attest:
            self.assert_recovery_refused(context, 'controller space is forbidden')
            self.assertEqual(attest.call_count, 0)
        world.terminals['t1']['labels'] = {}
        # A terminal the document already lists was not left unpublished by worker-open.
        document = copy.deepcopy(world.doc)
        world.doc['spaces'][0]['tabs'].append(dict(id='stray-tab', name='Stray', root=dict(
            id='stray-tab', type='row', children=[dict(id='stray-pane', type='block', content=dict(terminal=pane))])))
        self.assert_recovery_refused(context, 'already in the document')
        world.doc = document
        # A finished terminal whose publication had started is not the unpublished case.
        context['process'].terminate()
        context['process'].wait()
        world.terminals[pane]['state'] = 'finished'
        registry = json.loads(context['registry_raw'])
        member = next(m for m in registry['groups'][context['group_key']]['members']
                      if m['allocation_id'] == context['allocation'])
        member['publication_state'] = 'started'
        registry_path.write_text(json.dumps(registry))
        self.assert_recovery_refused(context, 'neither live nor an unpublished finished terminal')
        registry_path.write_bytes(context['registry_raw'])
        self.assertEqual(self.recover(task)['recovery']['outcome'], 'finished')

    def assert_recovery_keeps_a_foreign_rewrite(self, task):
        """Another writer hands the task over while recover-start proves the process: refuse, keep it."""
        import placement
        path, original = self.root / task / 'task.json', placement.attest_live_process
        before, rewritten = path.read_bytes(), []
        def attest(*args, **kwargs):
            proof = original(*args, **kwargs)
            if not rewritten:
                tasks.save_task(self.root, dict(tasks.read_task(self.root, task), owner='hc:fixture#t9'))
                rewritten.append(path.read_bytes())
            return proof
        with patch.object(placement, 'attest_live_process', attest):
            self.assert_refused('recovery owner, attempt or allocation changed', lambda: tasks.run(
                tasks.parser().parse_args(['recover-start', task, '--owner', self.owner]), self.root))
        self.assertEqual([path.read_bytes()], rewritten)
        self.assertEqual(list((self.root / task).glob('placement-*/*.start.json')), [])
        path.write_bytes(before)

    def test_hc_start_recovery_rechecks_its_ledger_before_publication(self):
        import placement
        context = self.recovery_ready_state()
        task = context['task']
        publish = placement.reconcile_publication
        def ledger_moves(*args, **kwargs):
            # Another ledger command rewrites the attempt after recover-start read it.
            record = tasks.read_task(self.root, task)
            record['attempts'][-1]['native_start']['fixture_change'] = True
            tasks.save_task(self.root, record)
            return publish(*args, **kwargs)
        with patch.object(placement, 'reconcile_publication', ledger_moves):
            self.assert_recovery_refused(context, 'recovery owner, attempt or allocation changed')
        # Window: publication checkpointed as started, document never written. The second run
        # records the proven process and never repeats a possible document mutation.
        group = placement.read_registry(self.root)['groups'][context['group_key']]
        member = next(m for m in group['members'] if m['allocation_id'] == context['allocation'])
        self.assertEqual(member['publication_state'], 'started')
        writes, _started = self.recovery_writes(context)
        # Without a tab there is no publication to recheck before; the start receipt is the first write.
        self.assert_recovery_keeps_a_foreign_rewrite(task)
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['layout']), ('started', 'absent'))
        self.assertEqual(self.recovery_writes(context), (writes, True))

    def test_hc_start_recovery_reattests_the_process_after_publication(self):
        import placement
        context = self.recovery_ready_state()
        world, pane = context['world'], context['pane']
        replacement = subprocess.Popen([str(NATIVE), '60'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(replacement.wait)
        self.addCleanup(replacement.terminate)
        time.sleep(.05)
        rpc = world.rpc
        def replaced_during_publication(method, params):
            if method == 'doc.set' and pane in json.dumps(params):
                world.terminals[pane]['foreground'] = {'pid': replacement.pid, 'argv': list(context['expected'])}
            return rpc(method, params)
        world.rpc = replaced_during_publication
        self.assert_refused('recovery process changed during publication', lambda: self.recover(context['task']))
        self.assertEqual(self.recovery_writes(context), (1, False))
        attempt = tasks.read_task(self.root, context['task'])['attempts'][-1]
        self.assertFalse(attempt.get('native_started', False))
        self.assertTrue(attempt['start_unknown'])
        # Window: published, no start receipt. The second run refuses and writes nothing.
        world.rpc = rpc
        world.terminals[pane]['foreground'] = {'pid': context['process'].pid, 'argv': list(context['expected'])}
        self.assert_recovery_refused(context, 'unfinished publication')

    def test_hc_start_recovery_refuses_a_newer_twin_of_the_live_worker(self):
        # Same binary, same argv and newer than the intent: every check but the saved proof accepts it.
        context = self.recovery_ready_state()
        world, pane, original = context['world'], context['pane'], context['process']
        time.sleep(.03)
        twin = self.inert_process()
        time.sleep(.03)
        world.terminals[pane]['foreground'] = {'pid': twin.pid, 'argv': list(context['expected'])}
        before = (self.root / context['task'] / 'task.json').read_bytes()
        self.assert_recovery_refused(context, 'another process than the one proven')
        self.assertEqual((self.root / context['task'] / 'task.json').read_bytes(), before)
        self.assertEqual((original.poll(), twin.poll()), (None, None))
        world.terminals[pane]['foreground'] = {'pid': original.pid, 'argv': list(context['expected'])}
        recovery = self.must_run('recover-start', context['task'], '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['layout'], recovery['process']['pid']),
                         ('started', 'placed', original.pid))

    def test_hc_start_recovery_without_a_process_proof_needs_the_owner(self):
        import placement
        context = self.recovery_ready_state()
        task, world, pane = context['task'], context['world'], context['pane']
        # What an earlier ledger left behind: every receipt except the process proof.
        saved, registry = context['saved'], json.loads(context['registry_raw'])
        drift = copy.deepcopy(registry['groups'][context['group_key']]['drift'])
        saved['attempts'][-1]['placement_drift'] = drift
        for member in [saved['attempts'][-1]['placement'], *registry['groups'][context['group_key']]['members']]:
            member.pop('hc_process_proof', None)
        saved['state'] = 'starting'
        tasks.save_task(self.root, saved)
        placement.save_registry(self.root, registry)
        native, writes = self.native_mutations(world), self.recovery_writes(context)
        result = self.must_run('recover-start', task, '--owner', self.owner)
        recovery, attempt = result['recovery'], result['task']['attempts'][-1]
        self.assertEqual((recovery['outcome'], recovery['group_state'], result['task']['state']),
                         ('unproven', 'displaced', 'needs-user'))
        self.assertTrue(attempt['start_unknown'])
        self.assertNotIn('native_started', attempt)
        self.assertEqual(attempt.get('placement_drift'), drift)
        self.assertEqual(placement.read_registry(self.root), registry)
        self.assertEqual((self.native_mutations(world), self.recovery_writes(context)), (native, writes))
        # Releasing a finished terminal adopts no process, so it needs no proof.
        context['process'].terminate()
        context['process'].wait()
        world.terminals[pane]['state'] = 'finished'
        released = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((released['outcome'], released['group_state']), ('finished', 'ready'))

    def test_hc_process_proof_names_exactly_its_own_start(self):
        import placement
        context = self.recovery_ready_state()
        saved = context['saved']
        attempt = saved['attempts'][-1]
        proven = placement.read_hc_process_proof(self.root, saved, attempt)
        self.assertEqual(proven['pid'], context['process'].pid)
        self.assertGreater(int(proven['start_identity']), attempt['native_start']['intent_boot_ticks'])
        path = Path(attempt['placement']['hc_process_proof']['path'])
        raw = path.read_bytes()
        path.write_bytes(raw + b' ')
        self.assert_recovery_refused(context, 'hc process proof changed')
        path.write_bytes(raw)
        def read(change):
            other = copy.deepcopy(attempt)
            change(other)
            return lambda: placement.read_hc_process_proof(self.root, saved, other)
        copied = path.with_name('copied.process.json')
        copied.write_bytes(raw)
        self.assert_refused('belongs to another allocation',
                            read(lambda other: other['placement']['hc_process_proof'].update(path=str(copied))))
        for change in [lambda other: other.update(nonce='f' * 16),
                       lambda other: other['placement'].update(terminal_id='foreign'),
                       lambda other: other['placement'].update(created_ms=1),
                       lambda other: other['placement']['hc_start_intent'].update(sha256='f' * 64),
                       lambda other: other['placement'].update(creation_sha256='f' * 64),
                       lambda other: other['placement'].update(native_sha256='f' * 64)]:
            self.assert_refused('hc process proof scope changed', read(change))

    def recovery_interrupted(self, after_lineage):
        """Stop recover-start after its start receipt (and optionally its `start` journal entry)."""
        import placement
        context = self.recovery_ready_state()
        class Interrupted(Exception):
            pass
        append = tasks.append_lineage_index
        def interrupted(root, origin, item, **kwargs):
            if item.get('kind') != 'start':
                return append(root, origin, item, **kwargs)
            if after_lineage:
                append(root, origin, item, **kwargs)
            raise Interrupted('fixture interruption')
        with patch.object(tasks, 'append_lineage_index', interrupted):
            self.assert_refused('fixture interruption', lambda: self.recover(context['task']))
        self.assertEqual(self.recovery_writes(context), (1, True))
        starts = [entry for entry in tasks.read_lineage_index(self.root, context['saved']['origin'])['entries']
                  if entry.get('kind') == 'start' and entry.get('allocation_id') == context['allocation']]
        self.assertEqual(len(starts), 1 if after_lineage else 0)
        saved = tasks.read_task(self.root, context['task'])
        self.assertTrue(saved['attempts'][-1]['start_unknown'])
        receipt = context['directory'] / (context['allocation'] + '.start.json')
        receipt_raw = receipt.read_bytes()
        self.assert_recovery_refused(context, 'unfinished publication|no ordered allocation and intent journal')
        self.assertEqual(receipt.read_bytes(), receipt_raw)
        group = placement.read_registry(self.root)['groups'][context['group_key']]
        self.assertEqual(group['state'], 'displaced')

    def test_hc_start_recovery_interrupted_after_start_receipt_refuses_a_second_run(self):
        self.recovery_interrupted(after_lineage=False)

    def test_hc_start_recovery_interrupted_after_start_journal_refuses_a_second_run(self):
        self.recovery_interrupted(after_lineage=True)

    def test_auto_allocation_records_frozen_launch_and_unused_shell(self):
        import placement
        world = self.world('herdr1')
        task = self.auto_claude_task()
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        shell = subprocess.Popen(['/bin/sh', '-c', 'read value'], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(shell.stdin.close)
        self.addCleanup(shell.wait)
        self.addCleanup(shell.terminate)
        original = world.native
        def native(argv, **kwargs):
            result = original(argv, **kwargs)
            if 'process-info' in argv and len(world.panes) >= 3 and argv[-1] == world.panes[-1]['pane_id']:
                result['result']['process_info'] = {'shell_pid': shell.pid, 'foreground_processes': [
                    {'pid': shell.pid, 'argv': ['/bin/sh', '-c', 'read value']}]}
            return result
        args = tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                                         '--herdr-session', 'fixture', '--launch-file', str(launch_file)])
        with patch.object(placement, 'native', native):
            raw_bind = tasks.parser().parse_args(['bind', task, '--owner', self.owner,
                                                  '--pane', 'w1:p9', '--terminal-id', 'foreign'])
            with self.assertRaisesRegex(ValueError, 'receipted allocation'):
                tasks.run(raw_bind, self.root)
            try:
                allocated = tasks.run(args, self.root)['placement']
            except (ValueError, KeyError) as error:
                self.fail('valid managed allocation did not return a shell receipt: ' + str(error))
            self.assertIn('unused_shell', allocated)
            self.assertIn('launch_binding', allocated)
            self.assertEqual(allocated['unused_shell']['pid'], shell.pid)
            self.assertEqual(allocated['launch_binding']['path'], str(launch_file))
            saved = tasks.read_task(self.root, task)['attempts'][-1]['placement']
            self.assertEqual(saved['unused_shell'], allocated['unused_shell'])
            bind = tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', allocated['pane'],
                                              '--terminal-id', allocated['terminal_id']])
            bound = tasks.run(bind, self.root)['task']
            self.assertEqual(bound['state'], 'starting')
            self.assertEqual(bound['attempts'][-1]['binding_state'], 'allocated_not_started')
            self.assertTrue(tasks.lineage_zero_execution(self.root, bound)['no_prior_execution'])
            changed = copy.deepcopy(bound)
            changed['attempts'][-1]['placement']['unused_shell']['pid'] += 1
            tasks.save_task(self.root, changed)
            self.assertFalse(tasks.lineage_zero_execution(self.root, changed)['no_prior_execution'])
            with self.assertRaisesRegex(ValueError, 'shell identity differs'):
                tasks.run(bind, self.root)
            tasks.save_task(self.root, bound)
            started = copy.deepcopy(bound)
            started['attempts'][-1]['native_started'] = True
            self.assertFalse(tasks.lineage_zero_execution(self.root, started)['no_prior_execution'])
            running = tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'running',
                                                '--note', 'fixture', '--evidence', 'fixture'])
            with self.assertRaisesRegex(ValueError, 'has not started'):
                tasks.run(running, self.root)
            before = self.creates(world)
            launch_file.write_text(json.dumps(launch, indent=2))
            with self.assertRaisesRegex(ValueError, 'immutable recipe'):
                tasks.run(args, self.root)
            self.assertEqual(self.creates(world), before)

    def test_new_policy_hold_after_inventory_blocks_native_creation(self):
        import placement
        world = self.world('herdr1')
        task = self.task('herdr1')
        before = self.creates(world)
        original = placement.Herdr.create_group
        def hold(backend, group, cwd):
            record = tasks.read_task(self.root, task)
            record['policy_hold'] = {'state': 'active', 'source': 'exclusion_violation', 'harness': 'codex'}
            tasks.save_task(self.root, record)
            return original(backend, group, cwd)
        with patch.object(placement.Herdr, 'create_group', hold):
            with self.assertRaisesRegex(ValueError, 'exclusion_violation_needs_owner'):
                self.open(task)
        self.assertEqual(self.creates(world), before)

    def test_trust_drift_after_inventory_blocks_native_creation(self):
        import placement
        world = self.world('herdr1')
        task = self.task('herdr1')
        before = self.creates(world)
        original = placement.Herdr.create_group
        def drift(backend, group, cwd):
            (self.home / '.agents/codex-homes/dev/config.toml').write_text('')
            return original(backend, group, cwd)
        with patch.object(placement.Herdr, 'create_group', drift):
            with self.assertRaisesRegex(ValueError, 'codex_trust_converge_required'):
                self.open(task)
        self.assertEqual(self.creates(world), before)

    def test_hc_legacy_recipe_requires_native_verification(self):
        world = self.world('hc')
        task = self.task('hc')
        record = tasks.read_task(self.root, task)
        record['attempts'][-1].pop('launch_plan')
        tasks.save_task(self.root, record)
        recipe = {'source': 'legacy-native', 'fallback_reason': 'fixture', 'kind': 'codex',
                  'model': 'model', 'effort': 'low', 'profile': 'dev', 'cwd': str(self.repo),
                  'argv': ['codex', '--no-daemon', '-m', 'model', '-c', 'model_reasoning_effort=low',
                           'fixture', '--dangerously-bypass-approvals-and-sandbox'],
                  'env_set': {}, 'env_unset': []}
        path = self.root / task / 'legacy-launch.json'
        path.write_text(json.dumps(recipe))
        args = tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                                          '--hc-session', 'fixture', '--launch-file', str(path)])
        before = self.creates(world)
        with self.assertRaisesRegex(ValueError, 'legacy native launch recipe verification is unavailable'):
            tasks.run(args, self.root)
        self.assertEqual(self.creates(world), before)
        # Plan line 231: only the documented construction; everything else refuses before creation.
        base = ['codex', '--no-daemon', '-m', 'model', '-c', 'model_reasoning_effort=low']
        smuggled = {'generic config': base + ['-c', 'sandbox_mode="danger-full-access"', 'fixture'],
                    'equal-form alias': ['codex', '--no-daemon', '--model=model', '-c', 'model_reasoning_effort=low', 'fixture'],
                    'duplicate model': base[:4] + ['-m', 'model'] + base[4:] + ['fixture'],
                    'option in the prompt slot': base + ['--full-auto'],
                    'two prompts': base + ['fixture', 'second'],
                    'no prompt': base,
                    'another model': ['codex', '--no-daemon', '-m', 'other', '-c', 'model_reasoning_effort=low', 'fixture'],
                    'another executable': ['bash'] + base[1:] + ['fixture']}
        for name, argv in smuggled.items():
            path.write_text(json.dumps(dict(recipe, argv=argv)))
            with self.subTest(argv=name), self.assertRaisesRegex(ValueError, 'legacy native launch recipe'):
                tasks.run(args, self.root)
            self.assertEqual(self.creates(world), before)
        record = tasks.read_task(self.root, task)
        self.assertFalse(tasks.placement.verify_legacy_recipe(self.root, dict(record, quota_policy='auto-v1'),
                                                              record['attempts'][-1], dict(recipe, argv=base + ['fixture'])))
        claude = dict(record['attempts'][-1], kind='claude', model='sonnet', effort='medium', launch_options=[])
        documented = ['claude', 'fixture', '--model', 'sonnet', '--effort', 'medium']
        self.assertTrue(tasks.placement.verify_legacy_recipe(self.root, record, claude, {'argv': documented}))
        for name, argv in (('extra settings', documented + ['--settings', '/tmp/x']),
                           ('print in the prompt slot', ['claude', '--print', '--model', 'sonnet', '--effort', 'medium'])):
            with self.subTest(claude=name):
                self.assertFalse(tasks.placement.verify_legacy_recipe(self.root, record, claude, {'argv': argv}))
        recipe['argv'].pop()
        path.write_text(json.dumps(recipe))
        try:
            opened = tasks.run(args, self.root)
        except ValueError as error:
            self.fail('the documented legacy-native Codex construction must open: ' + str(error))
        self.assertIn('placement', opened)

    def test_hc_worker_recipe_cannot_change_frozen_prompt(self):
        world = self.world('hc')
        task = self.task('hc')
        recipe = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'frozen request']), self.root)
        recipe['argv'][-1] = 'different request'
        path = self.root / task / 'tampered-launch.json'
        path.write_text(json.dumps(recipe))
        args = tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                                          '--hc-session', 'fixture', '--launch-file', str(path)])
        before = self.creates(world)
        with self.assertRaisesRegex(ValueError, 'immutable profile/session/options'):
            tasks.run(args, self.root)
        self.assertEqual(self.creates(world), before)
        recipe['argv'][-1] = 'frozen request'
        path.write_text(json.dumps(recipe))
        self.assertIn('placement', tasks.run(args, self.root))
        self.assertGreater(len(self.creates(world)), len(before))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        skills_gate_off(self)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.managed = self.home / 'Projects'
        self.managed.mkdir(mode=0o700)
        self.repo = self.managed / 'repo'
        self.repo.mkdir(mode=0o700)
        self.owner = '/fixture/socket#w1:p1'

    def world(self, route='herdr1'):
        import placement
        world = NativeWorld(route)
        self.native_world=world
        self.owner = world.owner
        self.addCleanup(patch.stopall)
        patch.object(placement, 'native', world.native).start()
        patch.object(placement.Connect, 'request', lambda connection, method, params: world.rpc(method, params)).start()
        patch.object(placement.Connect, '__enter__', lambda connection: connection).start()
        patch.object(placement.Connect, '__exit__', lambda *args: None).start()
        patch.dict(os.environ, {}, clear=False).start()
        os.environ.pop('HC_SOCKET', None)
        os.environ['HC_SESSION'] = 'fixture'
        return world

    def task(self, route='herdr1', kind='codex'):
        if not (self.repo / '.git').exists():
            subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        main = self.home / '.codex/config.toml'
        profile = self.home / '.agents/codex-homes/dev/config.toml'
        main.parent.mkdir(parents=True, exist_ok=True)
        profile.parent.mkdir(parents=True, exist_ok=True)
        table = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(self.repo))
        for config in (main, profile):
            prior = config.read_text() if config.exists() else ''
            if table not in prior:
                config.write_text(prior + table)
        patch.object(Path, 'home', return_value=self.home).start()
        self.addCleanup(patch.stopall)
        new = tasks.run(tasks.parser().parse_args(['new', '--owner', self.owner,
            '--topic', 'fixture', '--cwd', str(self.repo), '--scope', 'fixture',
            '--acceptance', 'fixture', '--linear-waiver', 'fixture owner waiver', *legacy_new_args(self.root, self.owner),
            '--workspace-mode', 'repository_read']), self.root)['task']
        plan = self.root / ('plan-'+new['id']+'.json')
        argv = (['codex', '--no-daemon', '-m', 'model', '-c', 'model_reasoning_effort=low']
                if kind == 'codex' else ['claude', '--model', 'model', '--effort', 'low'])
        recipe = dict(route=route, harness=kind, profile='dev', launch_ready=True,
                      argv=argv,
                      env_set={}, env_unset=[])
        if kind == 'claude' and route in ('hc', 'herdr1'):
            recipe['worker_floor'] = deploy_worker_floor(self.home)
        plan.write_text(json.dumps(recipe))
        tasks.run(tasks.parser().parse_args(['attempt', new['id'], '--owner', self.owner,
            '--kind', kind, '--model', 'model', '--effort', 'low', '--profile', 'dev',
            '--route', route, '--plan', str(plan), '--reason', 'fixture']), self.root)
        return new['id']

    def auto_claude_task(self, route='herdr1', reserve=True):
        import placement
        patch.object(Path, 'home', return_value=self.home).start()
        self.addCleanup(patch.stopall)
        fixture_bin = self.home / 'bin'
        fixture_bin.mkdir(exist_ok=True)
        if not (fixture_bin / 'claude').exists():
            (fixture_bin / 'claude').symlink_to(NATIVE)
        patch.dict(os.environ, {'PATH': str(fixture_bin) + os.pathsep + os.environ['PATH']}).start()
        setup = self.managed / 'setup'
        setup.mkdir(exist_ok=True)
        subprocess.run(['git', 'init', '-q', str(setup)], check=True)
        sources = setup / 'cookbooks/claude-code/files/instructions/generated'
        sources.mkdir(parents=True, exist_ok=True)
        (sources / 'common.claude.md').write_text('common fixture')
        (sources / 'dev.claude.md').write_text('dev fixture')
        profile = self.home / '.agents/profiles/dev.claude.md'
        profile.parent.mkdir(parents=True, exist_ok=True)
        rendered = b'common fixture\ndev fixture'
        profile.write_bytes(rendered)
        origin = legacy_new_args(self.root, self.owner)
        origin[origin.index('--quota-policy') + 1] = 'auto-v1'
        pos = origin.index('--legacy-reason')
        del origin[pos:pos + 2]
        task = tasks.run(tasks.parser().parse_args(['new', '--owner', self.owner, '--topic', 'fixture',
            '--cwd', str(self.repo), '--scope', 'task-local', '--acceptance', 'fixture',
            '--linear-waiver', 'fixture', *origin]), self.root)['task']
        directory = self.root / task['id']
        plan_file = directory / 'plan.json'
        native_session = str(uuid.uuid4())
        plan = {'harness': 'claude', 'profile': 'dev', 'route': route, 'model': 'opus', 'effort': 'high',
                'cwd': str(self.repo), 'launch_ready': True, 'task_id': task['id'],
                'owner_epoch': placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
                'profile_file': str(profile), 'source_root': str(sources),
                'instruction_bytes': len(rendered), 'instruction_sha256': hashlib.sha256(rendered).hexdigest(),
                'native_session_id': native_session,
                'claude_config_home': str(self.home / '.claude'),
                'argv': ['claude', '--model', 'opus', '--effort', 'high', '--append-system-prompt-file', str(profile),
                         '--session-id', native_session],
                'worker_floor': deploy_worker_floor(self.home),
                'env_set': {'CLAUDE_CODE_DISABLE_CLAUDE_MDS': '1'}, 'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL']}
        plan_file.write_text(json.dumps(plan))
        selection = {'schema': 'quota-selection-request-v1', 'task_id': task['id'],
            'owner_epoch': placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
            'work_type': 'Documents, PRDs', 'stage': None, 'review_author': None, 'failed_check': False,
            'long_work': False, 'base_models': None, 'profile': 'dev', 'route': route,
            'allowed_harnesses': ['claude'], 'required_tools': [],
            'plans': {'claude': {'path': str(plan_file), 'sha256': hashlib.sha256(plan_file.read_bytes()).hexdigest()}}}
        request = directory / 'selection.json'
        request.write_text(json.dumps(selection))
        tasks.run(tasks.parser().parse_args(['quota', task['id'], '--owner', self.owner, '--selection-file', str(request),
            '--selection-sha256', hashlib.sha256(request.read_bytes()).hexdigest()]), self.root)
        if reserve:
            tasks.run(tasks.parser().parse_args(['attempt', task['id'], '--owner', self.owner, '--kind', 'claude',
                '--model', 'opus', '--effort', 'high', '--profile', 'dev', '--route', route,
                '--plan', str(plan_file), '--reason', 'fixture']), self.root)
        return task['id']

    def auto_codex_task(self, route='herdr1'):
        """An auto-v1 Codex task through real new/quota/attempt/launch-command, with an inert native codex binary.

        `self.codex_install` is what the installation reads as; a test changes it to replace the installation.
        """
        import agy
        import placement
        patch.object(Path, 'home', return_value=self.home).start()
        self.addCleanup(patch.stopall)
        package, fixture_bin = self.home / 'codex-package', self.home / 'bin'
        executable = package / 'codex'
        for directory in (package, fixture_bin):
            directory.mkdir(mode=0o700, exist_ok=True)
        if not executable.exists():
            owned_codex_copy(executable)
            (fixture_bin / 'codex').symlink_to(executable)
        self.codex_install = {'native_executable': str(executable), 'native_executable_stat': agy.executable_stat(executable),
                              'launcher': str(package / 'codex.js'), 'launcher_version': '1.2.3'}
        patch.object(placement, 'inspect_installed_codex', lambda *_args, **_kwargs: dict(self.codex_install)).start()
        patch.dict(os.environ, {'PATH': str(fixture_bin) + os.pathsep + os.environ['PATH']}).start()
        profile_home = self.home / '.agents/codex-homes/dev'
        table = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(self.repo))
        for directory in (self.home / '.codex', profile_home):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / 'config.toml').write_text(table)
        setup = self.managed / 'setup'
        for repository in (self.repo, setup):
            subprocess.run(['git', 'init', '-q', str(repository)], check=True)
        sources = setup / 'cookbooks/claude-code/files/instructions/generated'
        sources.mkdir(parents=True, exist_ok=True)
        (sources / 'common.codex.md').write_text('common fixture')
        (sources / 'dev.codex.md').write_text('dev fixture')
        rendered = b'common fixture\ndev fixture'
        (profile_home / 'AGENTS.md').write_bytes(rendered)
        origin = legacy_new_args(self.root, self.owner)
        origin[origin.index('--quota-policy') + 1] = 'auto-v1'
        pos = origin.index('--legacy-reason')
        del origin[pos:pos + 2]
        task = self.must_run('new', '--owner', self.owner, '--topic', 'codex fixture', '--cwd', self.repo,
                             '--scope', 'task-local', '--acceptance', 'fixture', '--linear-waiver', 'fixture',
                             *origin, '--workspace-mode', 'repository_read')['task']
        directory = self.root / task['id']
        model, effort = 'gpt-6.1-sol', 'high'
        catalog = directory / 'codex-catalog.json'
        catalog.write_text(json.dumps({'models': [{'slug': model, 'supported_reasoning_levels': [{'effort': effort}]}]}))
        plan = {'harness': 'codex', 'profile': 'dev', 'route': route, 'model': model, 'effort': effort,
                'cwd': str(self.repo), 'launch_ready': True, 'task_id': task['id'],
                'owner_epoch': placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
                'profile_file': str(profile_home / 'AGENTS.md'), 'codex_home': str(profile_home),
                'source_root': str(sources), 'instruction_bytes': len(rendered),
                'instruction_sha256': hashlib.sha256(rendered).hexdigest(),
                'codex_trust': placement.codex_trust_evidence(self.repo, self.home, profile_home / 'config.toml'),
                'catalog_path': str(catalog), 'catalog_sha256': hashlib.sha256(catalog.read_bytes()).hexdigest(),
                'installed_codex': dict(self.codex_install), 'native_executable': str(executable),
                'native_executable_stat': self.codex_install['native_executable_stat'],
                'argv': ['codex', '--no-daemon', '-C', str(self.repo), '-m', model,
                         '-c', 'model_reasoning_effort="' + effort + '"', '-c', 'project_doc_max_bytes=0'],
                'env_set': {'CODEX_HOME': str(profile_home)},
                'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL', 'OPENAI_API_KEY', 'CODEX_API_KEY']}
        plan_file = directory / 'plan.json'
        plan_file.write_text(json.dumps(plan))
        (directory / 'selection.json').write_text(json.dumps({'schema': 'quota-selection-request-v1', 'task_id': task['id'],
            'owner_epoch': placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
            'work_type': 'Operations, infrastructure changes', 'stage': None, 'review_author': None,
            'failed_check': False, 'long_work': False, 'base_models': None, 'profile': 'dev', 'route': route,
            'allowed_harnesses': ['codex'], 'required_tools': [],
            'plans': {'codex': {'path': str(plan_file), 'sha256': hashlib.sha256(plan_file.read_bytes()).hexdigest()}}}))
        self.renew_selection(task['id'])
        self.must_run('attempt', task['id'], '--owner', self.owner, '--kind', 'codex', '--model', model,
                      '--effort', effort, '--profile', 'dev', '--route', route, '--plan', plan_file, '--reason', 'fixture')
        brief = directory / 'brief-1.md'
        brief.write_text('fixture brief')
        self.fixture_prompts = {task['id']: 'Read ' + str(brief)}
        return task['id'], executable

    AGY_LABELS = {'gemini-4-hydrogen-low': 'Gemini 4 Hydrogen (Low)', 'gemini-4-hydrogen-medium': 'Gemini 4 Hydrogen (Medium)',
                  'gemini-4-hydrogen-high': 'Gemini 4 Hydrogen (High)', 'gemini-4-neon-high': 'Gemini 4 Neon (High)',
                  'gemini-4-neon-xhigh': 'Gemini 4 Neon (XHigh)'}

    def auto_agy_task(self, route='herdr1', reserve=True):
        """An auto-v1 agy task through real new/quota/attempt, with an inert executable as the native agy."""
        import agy
        import placement
        patch.object(Path, 'home', return_value=self.home).start()
        self.addCleanup(patch.stopall)
        fixture_bin = self.home / 'bin'
        fixture_bin.mkdir(exist_ok=True)
        if not (fixture_bin / 'agy').exists():
            (fixture_bin / 'agy').symlink_to(NATIVE)
        patch.dict(os.environ, {'PATH': str(fixture_bin) + os.pathsep + os.environ['PATH']}).start()
        origin = legacy_new_args(self.root, self.owner)
        origin[origin.index('--quota-policy') + 1] = 'auto-v1'
        pos = origin.index('--legacy-reason')
        del origin[pos:pos + 2]
        task = tasks.run(tasks.parser().parse_args(['new', '--owner', self.owner, '--topic', 'agy fixture',
            '--cwd', str(self.repo), '--scope', 'task-local', '--acceptance', 'fixture',
            '--linear-waiver', 'fixture', *origin]), self.root)['task']
        directory = self.root / task['id']
        executable = NATIVE
        exe_stat = agy.executable_stat(executable)
        catalog = directory / 'agy-catalog.json'
        catalog.write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
            'executable_stat': exe_stat,
            'models': [{'id': name, 'label': label} for name, label in self.AGY_LABELS.items()]}))
        plan = {'harness': 'agy', 'route': route, 'cwd': str(self.repo), 'profile': 'dev',
                'model': 'gemini-4-hydrogen-medium', 'effort': 'medium', 'reason': 'owner agy cell',
                'task_id': task['id'], 'owner_epoch': placement.owner_epoch(task),
                'origin_receipt_sha256': task['origin']['receipt_sha256'], 'profile_isolated': False,
                'launch_ready': False, 'native_route_supported': True, 'profile_file': None,
                'instruction_bytes': None, 'instruction_sha256': None,
                'argv': ['agy', '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium'],
                'env_set': {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}, 'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL'],
                'catalog_path': str(catalog), 'catalog_sha256': hashlib.sha256(catalog.read_bytes()).hexdigest(),
                'native_executable': str(executable), 'native_executable_stat': exe_stat}
        plan_file = directory / 'agy-plan.json'
        plan_file.write_text(json.dumps(plan))
        selection = {'schema': 'quota-selection-request-v1', 'task_id': task['id'],
            'owner_epoch': placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
            'work_type': 'Implementation, well specified', 'stage': None, 'review_author': None,
            'failed_check': False, 'long_work': False, 'base_models': None, 'profile': 'dev', 'route': route,
            'allowed_harnesses': ['agy'], 'required_tools': [],
            'plans': {'agy': {'path': str(plan_file), 'sha256': hashlib.sha256(plan_file.read_bytes()).hexdigest()}}}
        request = directory / 'selection.json'
        request.write_text(json.dumps(selection))
        tasks.run(tasks.parser().parse_args(['quota', task['id'], '--owner', self.owner, '--selection-file',
            str(request), '--selection-sha256', hashlib.sha256(request.read_bytes()).hexdigest()]), self.root)
        self.agy_plan_file = plan_file
        if reserve:
            tasks.run(tasks.parser().parse_args(self.agy_reserve_argv(task['id'], route=route)), self.root)
        return task['id']

    def agy_reserve_argv(self, task, **override):
        values = dict(kind='agy', model='gemini-4-hydrogen-medium', effort='medium', profile='dev',
                      route='herdr1', plan=str(self.agy_plan_file))
        values.update(override)
        return ['attempt', task, '--owner', self.owner, '--kind', values['kind'], '--model', values['model'],
                '--effort', values['effort'], '--profile', values['profile'], '--route', values['route'],
                '--default-plan', values['plan'], '--reason', 'owner agy cell']

    def agy_launch(self, task, prompt='fixture prompt', name='launch.json'):
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', prompt]), self.root)
        path = self.root / task / name
        path.write_text(json.dumps(launch))
        return launch, path

    def agy_native(self, world, launch, kind='agy', executable=NATIVE):
        """Wrap NativeWorld: agent start spawns an inert process whose foreground argv the test controls."""
        import placement
        shell = subprocess.Popen(['/bin/sh', '-c', 'read value'], stdin=subprocess.PIPE,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(shell.stdin.close)
        self.addCleanup(shell.wait)
        self.addCleanup(shell.terminate)
        state = {'process': None, 'argv': list(launch['argv']), 'pid': None, 'starts': 0,
                 'on_pane_read': None, 'pre_start': None, 'lose_reply': False, 'shell_pid': None}
        original = world.native
        def native(argv, **kwargs):
            args = argv[3:] if argv and argv[0] == 'herdr' else []
            if args[:2] == ['pane', 'run']:
                world.calls.append(copy.deepcopy(argv))
                return quiet_pane_run(kwargs)
            if args[:2] == ['pane', 'read']:
                world.calls.append(copy.deepcopy(argv))
                if state['on_pane_read']:
                    state['on_pane_read']()
                return '$ '
            if args[:2] == ['agent', 'start']:
                world.calls.append(copy.deepcopy(argv))
                state['starts'] += 1
                self.assertEqual(args[args.index('--') + 1:], launch['argv'][1:])
                time.sleep(.03)
                child = self.inert_process(executable)
                state['process'] = child
                world.panes[-1].update(agent=kind, name=args[2], agent_status='working', pid=child.pid)
                if state['lose_reply']:
                    raise ValueError('native response lost after start')
                return {'result': {'started': True}}
            result = original(argv, **kwargs)
            if 'process-info' in argv and len(world.panes) >= 3 and argv[-1] == world.panes[-1]['pane_id']:
                child = state['process']
                if child is None and state['pre_start']:
                    result['result']['process_info'] = copy.deepcopy(state['pre_start'])
                else:
                    foreground = {'pid': state['pid'] or (child.pid if child else shell.pid),
                                  'argv': state['argv'] if child else ['/bin/sh', '-c', 'read value']}
                    result['result']['process_info'] = {'shell_pid': state['shell_pid'] or shell.pid,
                                                        'foreground_processes': [foreground]}
            return result
        patch.object(placement, 'native', native).start()
        return state

    def agy_started(self, prompt='fixture prompt'):
        """Fresh agy worker: real launch-command → worker-open → pending bind → worker-start."""
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task, prompt)
        state = self.agy_native(world, launch)
        opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)['placement']
        tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', opened['pane'],
            '--terminal-id', opened['terminal_id']]), self.root)
        try:
            tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
        except (ValueError, KeyError, OSError) as error:
            self.fail('valid agy native start was refused: ' + str(error))
        return world, task, launch, state

    def test_herdr1_start_worker_accepts_empty_pane_run_stdout(self):
        world, task, _, state = self.agy_started()
        typed = [call for call in world.calls if call[:1] == ['herdr'] and call[3:5] == ['pane', 'run']]
        self.assertEqual(len(typed), 1)
        self.assertEqual(state['starts'], 1)
        self.assertIs(tasks.read_task(self.root, task)['attempts'][-1]['native_started'], True)

    def open(self, task, route='herdr1', command='worker-open', extra=(),session='fixture',prompt='fixture prompt'):
        argv = [command, task, '--owner', self.owner,
                '--hc-session' if route == 'hc' else '--herdr-session', session, *extra]
        if route == 'hc' and command == 'worker-open':
            recipe = tasks.run(tasks.parser().parse_args(['launch-command', task,
                '--owner', self.owner, '--prompt', prompt]), self.root)
            path = self.root / task / 'launch-1.json'
            path.write_text(json.dumps(recipe))
            argv += ['--launch-file', str(path)]
        return tasks.run(tasks.parser().parse_args(argv), self.root)

    def creates(self, world):
        return [c for c in world.calls if 'create' in c or (c[0] == 'hc' and c[1] == 'run')]

    def test_target_proof_refuses_before_mutation(self):
        world = self.world()
        task = self.task()
        for field, bad in [('verified', False), ('socket', '/other'), ('session', 'other'),
                           ('pane_id', 'w1:p9'), ('owner', '/other#w1:p1')]:
            original = world.proof[field]
            world.proof[field] = bad
            with self.assertRaises(ValueError):
                self.open(task)
            self.assertEqual(self.creates(world), [])
            world.proof[field] = original
        world.panes = []
        with self.assertRaises(ValueError):
            self.open(task)
        self.assertEqual(self.creates(world), [])

    def queued(self, *extra):
        patch.object(Path, 'home', return_value=self.home).start()
        self.addCleanup(patch.stopall)
        return tasks.run(tasks.parser().parse_args(['new', '--owner', self.owner, '--topic', 'fixture',
            '--cwd', str(self.repo), '--scope', 'fixture', '--acceptance', 'fixture',
            '--linear-waiver', 'fixture owner waiver', *legacy_new_args(self.root, self.owner), *extra]), self.root)['task']['id']

    def reserve(self, task, *extra, kind='claude'):
        return tasks.run(tasks.parser().parse_args(['attempt', task, '--owner', self.owner, '--kind', kind,
            '--model', 'sonnet', '--effort', 'low', '--profile', 'dev', '--reason', 'fixture cause', *extra]), self.root)['attempt']

    def refuses(self, task, reason, *extra, **kwargs):
        """A refused reservation must leave the ledger, the lineage index and the budget untouched."""
        def state():
            files = [self.root / task / 'task.json', *sorted((self.root / '.quota-lineage').glob('*'))]
            return [path.read_bytes() for path in files]
        before = state()
        with self.assertRaisesRegex(ValueError, reason):
            self.reserve(task, *extra, **kwargs)
        self.assertEqual(state(), before)

    def test_route_is_derived_only_from_a_resolved_proof(self):
        import placement
        base = dict(verified=True, owner='owner', server='core', session='herd')
        for method, route, session in [('hc-foreground-ancestry', 'hc', 'core'),
                                       ('foreground-ancestry', 'herdr1', 'herd'),
                                       ('foreground-resume-session', 'herdr1', 'herd')]:
            with self.subTest(method=method):
                self.assertEqual(placement.derive_route(dict(base, method=method)),
                                 dict(route=route, session=session, owner='owner', method=method))
                for change in [dict(verified=False), dict(verified='true'), dict(server=None, session=None)]:
                    with self.assertRaisesRegex(ValueError, 'no worker route'):
                        placement.derive_route(dict(base, method=method, **change))
        for method in ('session-visual-challenge', 'inherited', None):
            with self.subTest(method=method), self.assertRaisesRegex(ValueError, 'no worker route'):
                placement.derive_route(dict(base, method=method))

    def test_attempt_refuses_a_route_other_than_the_derived_one_before_reservation(self):
        for route, other in [('hc', 'herdr1'), ('herdr1', 'hc')]:
            with self.subTest(route=route):
                world = self.world(route)
                task = self.queued()
                self.refuses(task, 'derived from the verified controller', '--route', other)
                attempt = self.reserve(task)
                self.assertEqual((attempt['number'], attempt['route']), (1, route))
                self.assertEqual(attempt['route_decision'], dict(
                    route=route, session='fixture', owner=world.owner, method=world.proof['method']))
                self.assertEqual(self.reserve(self.queued(), '--route', route)['route'], route)
                self.assertEqual(self.creates(world), [])
        self.world('herdr1')
        self.assertEqual(self.reserve(self.queued(), '--route', 'herdr')['route'], 'herdr')
        self.world('hc')
        self.refuses(self.queued(), 'derived from the verified controller', '--route', 'herdr')

    def test_attempt_refuses_an_unverified_or_foreign_controller_on_every_route(self):
        from test_quota import fixture_agent_plan
        for route in ('hc', 'herdr1'):
            world = self.world(route)
            task = self.queued()
            for options in ([], ['--route', route], ['--route', 'agent', '--plan', fixture_agent_plan(self.root)]):
                for field, bad, reason in [('verified', False, 'verified controller owner'),
                                           ('owner', '/other#w1:p1', 'verified controller owner'),
                                           ('method', 'session-visual-challenge', 'no worker route')]:
                    with self.subTest(route=route, options=options[:2], field=field), \
                            patch.dict(world.proof, {field: bad}):
                        self.refuses(task, reason, *options)

    def test_agent_fallback_needs_every_condition(self):
        from test_quota import fixture_agent_plan
        self.world('hc')
        plan = ['--route', 'agent', '--plan', fixture_agent_plan(self.root)]
        self.refuses(self.queued(), 'launch_ready agent plan', '--route', 'agent')
        self.refuses(self.queued('--fresh-worker'), 'separate pane', *plan)
        self.refuses(self.queued(), 'supported local route', *plan, kind='codex')
        attempt = self.reserve(self.queued(), *plan)
        self.assertEqual(attempt['route'], 'agent')
        self.assertEqual((attempt['route_decision']['route'], attempt['route_decision']['agent_reason']),
                         ('hc', 'fixture cause'))
        fixture_agent_plan(self.root, launch_ready=False)
        self.refuses(self.queued(), 'ready plan', *plan)

    def needs_user(self, task):
        tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'needs-user',
                                             '--note', 'launch failed']), self.root)

    def test_agent_fallback_is_refused_after_a_terminal_start_was_attempted(self):
        import placement
        from test_quota import fixture_agent_plan
        agent = ['--route', 'agent', '--plan', fixture_agent_plan(self.root)]
        for route in ('hc', 'herdr1'):
            with self.subTest(route=route):
                # A failure before any native creation leaves the fallback available.
                world = self.world(route)
                task = self.task(route, kind='claude')
                backend = placement.Hc if route == 'hc' else placement.Herdr
                with patch.object(backend, 'inventory', side_effect=ValueError('incomplete discovery')), \
                        self.assertRaisesRegex(ValueError, 'incomplete discovery'):
                    self.open(task, route)
                self.assertEqual(self.creates(world), [])
                self.needs_user(task)
                self.assertEqual(self.reserve(task, *agent)['number'], 2)
                # A lost creation response may have started a worker.
                task = self.task(route, kind='claude')
                original = world.native
                def lost(argv, *args, **kwargs):
                    result = original(argv, *args, **kwargs)
                    # The shell anchor is created first; only the worker's own creation names the task.
                    if task[:8] in ' '.join(argv) and (argv[:2] == ['hc', 'run'] or argv[3:5] == ['tab', 'create']):
                        raise TimeoutError('fixture response lost')
                    return result
                with patch.object(placement, 'native', lost), self.assertRaises((TimeoutError, ValueError)):
                    self.open(task, route)
                self.assertEqual(tasks.read_task(self.root, task)['attempts'][0]['placement']['state'], 'creating')
                self.needs_user(task)
                self.refuses(task, 'after a terminal start', *agent)
        for field, value in [('pane', 't9'), ('terminal_id', 't9'), ('native_session', 'x'), ('start_unknown', True),
                             ('native_start', {'state': 'unknown'}), ('placement', {})]:
            with self.subTest(field=field):
                self.assertTrue(tasks.terminal_start_attempted({'route': 'hc', field: value}))
        self.assertFalse(tasks.terminal_start_attempted({'route': 'hc', 'placement': {'state': 'reserved'}}))

    def test_inherited_worker_on_the_other_route_is_not_reused(self):
        for before, after in [('herdr1', 'hc'), ('hc', 'herdr1')]:
            with self.subTest(before=before):
                self.world(before)
                task = self.queued()
                self.reserve(task)
                self.needs_user(task)
                old = self.owner
                self.world(after)
                tasks.run(tasks.parser().parse_args(['handoff', task, '--owner', old, '--to', self.owner,
                                                     '--note', 'fixture handoff']), self.root)
                self.refuses(task, 'same kind, model, effort and route', '--reuse-agent')
                self.refuses(task, 'derived from the verified controller', '--reuse-agent', '--route', before)
                self.assertEqual(self.reserve(task)['route'], after)

    def test_hc_controller_cannot_open_a_saved_herdr1_machine(self):
        world = self.world('hc')
        remote = ['--herdr-session', 'remote', '--machine', 'machine-id', '--remote-cwd', '/remote/cwd']
        task = self.queued()
        self.reserve(task)
        # Only an attempt inherited from a Herdr 1 controller can still carry this route.
        record = tasks.read_task(self.root, task)
        record['attempts'][0]['route'] = 'herdr1'
        tasks.save_task(self.root, record)
        for command in (['worker-open', task], ['helper-open', task, '--kind', 'shell']):
            with self.subTest(command=command[0]), \
                    patch.object(__import__('placement'), '_helper_resolver', lambda action: copy.deepcopy(world.proof)), \
                    self.assertRaisesRegex(ValueError, 'saved Herdr 1 machine'):
                tasks.run(tasks.parser().parse_args([*command, '--owner', self.owner, *remote]), self.root)
            self.assertEqual(self.creates(world), [])

    def test_group_and_allocation_reuse(self):
        import placement
        world = self.world()
        task = self.task()
        def checked(task):
            try:return self.open(task)
            except (ValueError,KeyError,TypeError,OSError):self.fail('verified open did not return its allocation; native creates='+str(len(self.creates(world))))
        first = checked(task)
        repeated = checked(task)
        self.assertFalse(first['already_open'])
        self.assertTrue(repeated['already_open'])
        self.assertEqual(first['placement'], repeated['placement'])
        other = checked(self.task())
        self.assertEqual(first['placement']['workspace_id'], other['placement']['workspace_id'])
        self.assertNotEqual(first['placement']['tab_id'], other['placement']['tab_id'])
        self.assertEqual(sum(c[3:5] == ['workspace', 'create'] for c in world.calls), 1)
        self.assertEqual(sum(c[3:5] == ['tab', 'create'] for c in world.calls), 2)
        group = next(iter(placement.read_registry(self.root)['groups'].values()))
        self.assertEqual(group['anchor']['role'], 'anchor')
        self.assertNotEqual(group['anchor']['pane'], first['placement']['pane'])

    def test_native_creation_response_loss_never_duplicates(self):
        world = self.world()
        task = self.task()
        world.fail_after = 'workspace'
        with self.assertRaises(ValueError):
            self.open(task)
        before = self.creates(world)
        world.fail_after = None
        with self.assertRaises(ValueError):
            self.open(task)
        self.assertEqual(self.creates(world), before)

    def test_receipt_and_anchor_identity_refuse_reuse(self):
        import placement
        world = self.world()
        self.open(self.task())
        group = next(iter(placement.read_registry(self.root)['groups'].values()))
        anchor = next(p for p in world.panes if p['pane_id'] == group['anchor']['pane'])
        registry = (self.root / 'worker-spaces.json').read_bytes()
        for field, bad in [('terminal_id', 'replacement'), ('agent', 'codex'), ('shell', False),
                           ('tab_id', 'moved')]:
            old = copy.deepcopy(anchor)
            (self.root / 'worker-spaces.json').write_bytes(registry)
            anchor[field] = bad
            with self.assertRaises(ValueError):
                self.open(self.task())
            anchor.clear(); anchor.update(old)
        (self.root / 'worker-spaces.json').write_bytes(registry)
        self.open(self.task())  # The anchor test cannot pass by always refusing reuse.
        Path(group['creation_receipt']).write_text('{}')
        before = self.creates(world)
        with self.assertRaises(ValueError):
            self.open(self.task())
        self.assertEqual(self.creates(world), before)

    def test_controller_and_focused_worker_geometry_unchanged(self):
        world = self.world()
        original = (world.focus, copy.deepcopy(world.geometry), world.input)
        try:first = self.open(self.task())['placement']
        except ValueError:
            self.assertEqual((world.focus,{k:world.geometry[k] for k in original[1]},world.input),original)
            self.fail('a verified allocation was refused')
        self.assertEqual((world.focus, {k:world.geometry[k] for k in original[1]}, world.input), original)
        world.focus = (first['workspace_id'], first['tab_id'], first['pane'])
        before = (world.focus, copy.deepcopy(world.geometry), world.input)
        self.open(self.task())
        self.assertEqual((world.focus, {k:world.geometry[k] for k in before[1]}, world.input), before)

    def test_native_response_workspace_cannot_redirect_creation_or_recovery(self):
        import placement
        world=self.world();self.open(self.task());task=self.task()
        original=world.native
        def native(argv,**kwargs):
            result=original(argv,**kwargs)
            if argv[3:5]==['tab','create']:result['result']['root_pane']['workspace_id']='w1'
            return result
        before=self.creates(world)
        with patch.object(placement,'native',native):
            with self.assertRaises(ValueError):self.open(task)
        self.assertEqual(len(self.creates(world)),len(before)+1)
        saved=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        self.assertNotEqual(saved['workspace_id'],'w1')
        self.assertTrue(Path(saved['creation_receipt']).is_file())
        calls=self.creates(world)
        with self.assertRaises(ValueError):self.open(task)
        self.assertEqual(self.creates(world),calls)

    def test_hc_exact_labels_native_identity_and_cas(self):
        world = self.world('hc')
        original = copy.deepcopy(world.doc)
        world.conflicts = 2
        first = self.open(self.task('hc'), 'hc')['placement']
        worker = world.terminals[first['pane']]
        self.assertEqual(worker['labels']['herdr.space'], first['workspace_id'])
        self.assertEqual(worker['labels']['herdr.tab'], first['tab_id'])
        self.assertEqual(worker['labels']['cos.allocation'], first['allocation_id'])
        self.assertFalse(worker['notify'])
        self.assertFalse(worker['die_with_parent'])
        self.assertEqual(worker['parent'], 't1')
        self.assertEqual(world.doc['spaces'][0], original['spaces'][0])
        self.assertEqual(world.doc['selection'], original['selection'])
        self.assertEqual(world.doc['unknown'], original['unknown'])
        owned = world.doc['spaces'][1]
        self.assertEqual(owned['id'], first['workspace_id'])
        self.assertEqual(len(owned['tabs']), 2)
        # A new group's space is named after the controller (hc-route.md); its id keeps the group key.
        self.assertEqual(owned['name'], 'Workers · t1')
        self.assertTrue(owned['id'].startswith('cos-workers-'))
        self.assertIn('concurrent', world.doc)
        self.assertEqual(world.input, '所有者の書きかけです'.encode())
        repeated = self.open(first['task_id'], 'hc')
        self.assertTrue(repeated['already_open'])
        self.assertEqual(len([c for c in self.creates(world) if c[0] == 'hc']), 2)

    def test_hc_owner_focused_worker_keeps_selection_zoom_and_existing_trees(self):
        world=self.world('hc');first=self.open(self.task('hc'),'hc')['placement']
        world.doc['selection']=dict(space=first['workspace_id'],tab=first['tab_id'],pane=first['doc_pane'])
        world.doc['spaces'][1]['zoomedPane']=first['doc_pane']
        original=copy.deepcopy(world.doc)
        self.open(self.task('hc'),'hc')
        self.assertEqual(world.doc['selection'],original['selection'])
        self.assertEqual(world.doc['spaces'][0],original['spaces'][0])
        self.assertEqual(world.doc['spaces'][1]['zoomedPane'],first['doc_pane'])
        self.assertEqual(world.doc['spaces'][1]['tabs'][:2],original['spaces'][1]['tabs'])
        self.assertEqual(world.input,'所有者の書きかけです'.encode())

    def test_hc_terse_listing_requires_each_exact_native_get(self):
        import placement
        world=self.world('hc')
        world.terminals['t9']=world.terminal('t9',{'herdr.space':'foreign-space','cos.owner':'foreign'})
        backend=placement.Hc(self.owner,'fixture',None,world.proof)
        listed=backend.call('ls','--all','--json')
        self.assertNotIn('created_ms',listed['terminals'][0])
        self.assertNotIn('labels',listed['terminals'][0])
        inventory=backend.inventory()
        self.assertEqual(inventory['terminals']['t9']['labels'],world.terminals['t9']['labels'])
        original=world.native
        for field,value in [('address','t8'),('created_ms',None),('labels',None),('state','finished')]:
            def native(argv,**kwargs):
                result=original(argv,**kwargs)
                if argv[1:3]==['get','--json'] and argv[-1]=='t9':result[field]=value
                return result
            with patch.object(placement,'native',native):
                with self.assertRaises(ValueError,msg=field):backend.inventory()
        self.assertEqual(self.creates(world),[])

    def test_hc_unpublished_foreign_space_label_blocks_anchor_creation(self):
        import placement
        world=self.world('hc');task=self.task('hc')
        target=dict(route='hc',session='fixture',socket_or_core=world.core,machine_id=None)
        key=placement.group_key(self.owner,target)
        foreign=world.terminal('t9',{'herdr.space':'cos-workers-'+key+'-g1','herdr.tab':'foreign-tab'})
        world.terminals['t9']=foreign
        before=(copy.deepcopy(world.doc),world.input)
        with self.assertRaises(ValueError):self.open(task,'hc')
        self.assertEqual(self.creates(world),[])
        self.assertEqual((world.doc,world.input),before)
        self.assertEqual(world.terminals['t9'],foreign)
        world.terminals['t9']['labels']={}
        self.assertIn('placement',self.open(task,'hc'))

    def test_reviewer_and_resumed_attempt_use_new_tabs_with_original_native_session(self):
        session='ff08475d-0627-4047-89fd-86a87f58e8dc'
        for route in ['herdr1','hc']:
            world,task,worker=self.fresh_worker('resume-'+route,route)
            record=tasks.read_task(self.root,task);old=copy.deepcopy(record['attempts'][-1]['placement'])
            reviewer=self.open(self.task(route),route)['placement']
            self.assertEqual(reviewer['group_key'],old['group_key']);self.assertNotEqual(reviewer['tab_id'],old['tab_id'])
            record['state']='retry';record['attempts'][-1].update(native_session=session,observed_session=session,
                observed_model='model',observed_effort='low',
                original_launch_request={'prompt':'fixture prompt'})
            tasks.save_task(self.root,record)
            tasks.run(tasks.parser().parse_args(['attempt',task,'--owner',self.owner,'--kind','codex',
                '--model','model','--effort','low','--profile','dev','--route',route,'--reuse-agent','--reason','fixture correction']),self.root)
            if route=='herdr1':
                world.panes.remove(worker)
                world.tabs[old['workspace_id']]=[t for t in world.tabs[old['workspace_id']] if t['tab_id']!=old['tab_id']]
            else:worker['state']='finished'
            resumed=self.open(task,route,prompt='correction')['placement']
            self.assertEqual(resumed['group_key'],old['group_key']);self.assertNotEqual(resumed['tab_id'],old['tab_id'])
            saved=tasks.read_task(self.root,task)
            self.assertEqual(saved['attempts'][0]['placement'],old)
            self.assertEqual(saved['attempts'][-1]['resume_session'],session)
            launch=tasks.run(tasks.parser().parse_args(['launch-command',task,'--owner',self.owner,'--prompt','correction']),self.root)
            self.assertIn(session,launch['argv'])

    def test_owner_closed_group_preserves_old_bindings(self):
        import placement
        world = self.world()
        task = self.task()
        original = self.open(task)['placement']
        wid = original['workspace_id']
        world.spaces = [s for s in world.spaces if s['workspace_id'] != wid]
        world.tabs.pop(wid)
        world.panes = [p for p in world.panes if p['workspace_id'] != wid]
        calls = self.creates(world)
        with self.assertRaises(ValueError):
            self.open(task)
        self.assertEqual(self.creates(world), calls)
        replacement = self.open(self.task())['placement']
        self.assertEqual(replacement['generation'], 2)
        self.assertNotEqual(replacement['workspace_id'], wid)
        self.assertEqual(tasks.read_task(self.root, task)['attempts'][0]['placement'], original)
        group = next(iter(placement.read_registry(self.root)['groups'].values()))
        self.assertEqual(group['history'][0]['generation'], 1)
        self.assertEqual(group['history'][0]['state'], 'missing')

    def test_moved_member_is_drift_and_never_rebound(self):
        world = self.world()
        task = self.task()
        original = self.open(task)['placement']
        worker = next(p for p in world.panes if p['pane_id'] == original['pane'])
        worker.update(pane_id='w1:p99', tab_id='w1:t1', workspace_id='w1',
                      name=tasks.read_task(self.root, task)['attempts'][0]['agent'],
                      agent='codex', agent_status='working')
        world.tabs[original['workspace_id']]=[t for t in world.tabs[original['workspace_id']] if t['tab_id']!=original['tab_id']]
        calls = self.creates(world)
        with self.assertRaises(ValueError):
            self.open(task)
        current = tasks.read_task(self.root, task)['attempts'][0]
        self.assertEqual(current['placement'], original)
        self.assertEqual(current['placement_drift']['pane'], 'w1:p99')
        self.assertEqual(self.creates(world), calls)
        self.assertFalse(any('move' in c or 'rebind' in c for c in world.calls))

    def preview(self, route='herdr1'):
        argv = ['closable', '--containers', '--owner', self.owner,
                '--hc-session' if route == 'hc' else '--herdr-session', 'fixture']
        return tasks.run(tasks.parser().parse_args(argv), self.root)

    def test_empty_anchor_positive_and_every_live_agent_negative(self):
        for route in ['herdr1', 'hc']:
            with self.subTest(route=route):
                patch.stopall()
                self.root = Path(self.tmp.name) / route
                self.root.mkdir(mode=0o700)
                world = self.world(route)
                first = self.open(self.task(route), route)['placement']
                self.settled_fixture(first)
                if route == 'herdr1':
                    world.panes = [p for p in world.panes if p['pane_id'] != first['pane']]
                    world.tabs[first['workspace_id']] = [t for t in world.tabs[first['workspace_id']] if t['tab_id'] != first['tab_id']]
                    anchor = next(p for p in world.panes if p['workspace_id'] == first['workspace_id'])
                else:
                    del world.terminals[first['pane']]
                    world.doc['spaces'][1]['tabs'] = world.doc['spaces'][1]['tabs'][:1]
                    anchor = world.terminals[world.doc['spaces'][1]['tabs'][0]['root']['children'][0]['content']['terminal']]
                self.assertEqual(len(self.preview(route)['candidates']), 1)
                for status in ['working', 'idle', 'done', 'blocked', 'unknown']:
                    if route == 'herdr1':
                        anchor.update(agent='codex', agent_status=status, shell=True)
                    else:
                        anchor.update(status={'state': status}, reported=True)
                    observed = self.preview(route)
                    self.assertEqual(observed['candidates'], [])
                    self.assertIn('live_agent', str(observed['refused']))
                self.assertFalse(any('close' in c or 'kill' in c or 'rm' in c for c in world.calls))

    def test_hc_target_override_replacement_and_missing_controller(self):
        world = self.world('hc')
        task = self.task('hc')
        with patch.dict(os.environ, HC_SOCKET='/other'):
            with self.assertRaises(ValueError):
                self.open(task, 'hc')
        self.assertEqual(self.creates(world), [])
        world.terminals['t1']['state'] = 'finished'
        with self.assertRaises(ValueError):
            self.open(task, 'hc')
        self.assertEqual(self.creates(world), [])
        world.terminals['t1']['state'] = 'live'
        self.open(task, 'hc')
        before = self.creates(world)
        world.core = 'replacement-core'
        with self.assertRaises(ValueError):
            self.open(task, 'hc')
        self.assertEqual(self.creates(world), before)

    def test_hc_timeout_reads_back_and_never_restarts(self):
        world = self.world('hc')
        world.doc_timeout = True
        task = self.task('hc')
        first = self.open(task, 'hc')
        self.assertEqual(len([c for c in self.creates(world) if c[0] == 'hc']), 2)
        self.assertTrue(self.open(task, 'hc')['already_open'])
        self.assertEqual(first['placement']['pane'], tasks.read_task(self.root, task)['attempts'][0]['placement']['pane'])

    def test_hc_third_conflict_stops_and_preserves_terminal(self):
        world = self.world('hc')
        task = self.task('hc')
        world.conflicts = 3
        with self.assertRaises(ValueError):
            self.open(task, 'hc')
        self.assertEqual(len([c for c in self.creates(world) if c[0] == 'hc']), 1)
        self.assertEqual(len([c for c in world.calls if c[:2] == ['rpc', 'doc.set']]), 3)
        self.assertEqual(len(world.terminals), 2)
        self.assertFalse(any('kill' in c or 'rm' in c for c in world.calls))

    def test_saved_creation_receipt_recovers_a_failed_ledger_save(self):
        import placement
        world = self.world()
        task = self.task()
        original = tasks.save_task
        injected = []
        def saving(root, record):
            member = record['attempts'][-1].get('placement', {})
            if member.get('state') == 'started' and not injected:
                injected.append(True)
                raise OSError('injected ledger save failure after native creation')
            return original(root, record)
        with patch.object(tasks, 'save_task', saving):
            with self.assertRaises(OSError):
                self.open(task)
        before = self.creates(world)
        recovered = self.open(task)
        self.assertTrue(recovered['already_open'])
        self.assertEqual(self.creates(world), before)
        self.assertEqual(recovered['placement']['state'], 'ready')
        placement.check_receipt(recovered['placement'])

    def test_saved_anchor_receipt_recovers_without_second_workspace(self):
        import placement
        world = self.world()
        task = self.task()
        original = placement.save_registry
        def saving(root, registry):
            group = next(iter(registry['groups'].values()))
            if group.get('creation_receipt'):
                raise OSError('injected post-create registry save failure')
            return original(root, registry)
        with patch.object(placement, 'save_registry', saving):
            with self.assertRaises(OSError):
                self.open(task)
        self.assertEqual(sum(c[3:5] == ['workspace', 'create'] for c in world.calls), 1)
        opened = self.open(task)
        self.assertFalse(opened['already_open'])
        self.assertEqual(sum(c[3:5] == ['workspace', 'create'] for c in world.calls), 1)
        self.assertEqual(sum(c[3:5] == ['tab', 'create'] for c in world.calls), 1)

    def test_foreign_label_and_missing_receipt_cannot_be_adopted(self):
        import placement
        world = self.world()
        target = dict(route='herdr1', session='fixture', socket_or_core='/fixture/socket', machine_id=None)
        key = placement.group_key(self.owner, target)
        world.spaces.append(dict(workspace_id='w9', label='cos-workers-'+key[:12]))
        world.tabs['w9'] = []
        with self.assertRaises(ValueError):
            self.open(self.task())
        self.assertEqual(self.creates(world), [])
        world.spaces.pop(); del world.tabs['w9']
        first = self.open(self.task())
        Path(first['placement']['creation_receipt']).unlink()
        before = self.creates(world)
        with self.assertRaises(ValueError):
            self.open(first['placement']['task_id'])
        self.assertEqual(self.creates(world), before)

    def test_hc_foreign_tree_refuses_before_another_native_run(self):
        world = self.world('hc')
        first = self.open(self.task('hc'), 'hc')
        before = self.creates(world)
        world.doc['spaces'][1]['tabs'].append(dict(id='foreign-tab', name='foreign',
            root=dict(id='foreign-root', type='block', content={'mod':'foreign'})))
        with self.assertRaises(ValueError):
            self.open(self.task('hc'), 'hc')
        self.assertEqual(self.creates(world), before)
        self.assertEqual(first['placement']['workspace_id'], world.doc['spaces'][1]['id'])

    def live_worker(self, route='herdr1', placed=True):
        world=self.world(route)
        world.proof['method']='hc-foreground-ancestry' if route=='hc' else 'foreground-ancestry'
        task=self.task(route)
        if placed:
            member=self.open(task,route)['placement']
            pane=member['pane']
            if route=='herdr1':
                tasks.run(tasks.parser().parse_args(['bind',task,'--owner',self.owner,
                    '--pane',pane,'--terminal-id',member['terminal_id']]),self.root)
        else:
            pane='w1:p2' if route=='herdr1' else 't2'
            record=tasks.read_task(self.root,task)
            record['attempts'][-1].update(pane=pane,terminal_id='legacy-term' if route=='herdr1' else pane)
            tasks.save_task(self.root,record)
            if route=='herdr1':
                world.panes.append(dict(workspace_id='w1',tab_id='w1:t1',pane_id=pane,
                    terminal_id='legacy-term',agent='codex',agent_status='working'))
                world.geometry[pane]=(0,0,60,40,False)
            else:
                world.terminals[pane]=world.terminal(pane,{'herdr.space':'owner','herdr.tab':'owner-tab'},
                    name=tasks.read_task(self.root,task)['attempts'][-1]['agent'],argv=['codex','--no-daemon'])
                world.doc['spaces'][0]['tabs'][0]['root']['children'].append(dict(
                    id='legacy-pane',type='block',content=dict(terminal=pane)))
        record=tasks.read_task(self.root,task); attempt=record['attempts'][-1]
        if route=='herdr1':
            worker=next(p for p in world.panes if p['pane_id']==pane)
            worker.update(agent='codex',name=attempt['agent'],agent_status='working',shell=False)
        else:
            worker=world.terminals[pane]; worker['status']={'state':'working'}
            worker['foreground']['argv']=['codex','--no-daemon']
        world.controller_proof=copy.deepcopy(world.proof)
        world.worker_proof=(dict(verified=True,method='hc-foreground-ancestry',owner='hc:fixture#'+pane,
            server='fixture',terminal_id=pane) if route=='hc' else dict(verified=True,
            method='foreground-ancestry',socket='/fixture/socket',session='fixture',pane_id=pane,
            workspace_id=worker['workspace_id'],tab_id=worker['tab_id']))
        import placement
        patch.object(placement,'_helper_resolver',lambda action:copy.deepcopy(world.proof),create=True).start()
        return world,task,worker

    def helper_call(self,task,route='herdr1',command='helper-open',ordinal=1,extra=(),credentials=True):
        record=tasks.read_task(self.root,task); attempt=record['attempts'][-1]
        argv=[command,task,'--owner',record['owner']]
        if command in {'helper-open','helper-delegate'}:
            argv+=['--hc-session' if route=='hc' else '--herdr-session','fixture']
        if credentials:
            argv+=['--attempt',str(attempt['number']),'--nonce',attempt['nonce']]
        if command=='helper-open' and ordinal is not None:
            argv+=['--ordinal',str(ordinal)]
        argv+=list(extra)
        try:
            return tasks.run(tasks.parser().parse_args(argv),self.root)
        except (ValueError,SystemExit,KeyError,TypeError,OSError) as error:
            return {'refused':str(error)}

    def authorization(self,task,route='herdr1',action='helper-open',overrides=None):
        import placement
        record=tasks.read_task(self.root,task); attempt=record['attempts'][-1]
        argv=['helper-open',task,'--owner',record['owner'],
            '--hc-session' if route=='hc' else '--herdr-session','fixture',
            '--attempt',str(attempt['number']),'--nonce',attempt['nonce'],'--ordinal','1']
        args=tasks.parser().parse_args(argv)
        for key,value in (overrides or {}).items(): setattr(args,key,value)
        try:
            backend,context=placement.authorize_helper_caller(self.root,record,args,action)
            return dict(backend=backend,context=context)
        except (ValueError,KeyError,TypeError,OSError) as error:
            return dict(refused=str(error))

    def fresh_worker(self,label,route='herdr1',placed=True):
        patch.stopall()
        self.root=Path(self.tmp.name)/label; self.root.mkdir(mode=0o700)
        return self.live_worker(route,placed)

    def test_helper_current_attempt_each_condition(self):
        cases=[('state','reviewing'),('state','needs-user'),('state','cancelled'),
               ('worker_settled',True),('ended_at','2100-01-01T00:00:00Z')]
        for index,(field,value) in enumerate(cases):
            world,task,worker=self.fresh_worker('current-'+str(index))
            world.proof=world.worker_proof
            self.assertIn('context',self.authorization(task))
            record=tasks.read_task(self.root,task)
            if field=='ended_at': record['attempts'][-1][field]=value
            else: record[field]=value
            tasks.save_task(self.root,record)
            before=self.creates(world)
            self.assertIn('refused',self.authorization(task),(field,value))
            self.assertEqual(self.creates(world),before)
            self.assertNotIn('helpers',tasks.read_task(self.root,task)['attempts'][-1])

    def test_helper_fixed_provider_and_no_copied_proof(self):
        import placement,pwd
        world,task,worker=self.live_worker()
        world.proof=world.worker_proof
        offset=len(world.calls)
        with patch.object(placement,'_helper_resolver',REAL_HELPER_RESOLVER):
            self.assertIn('context',self.authorization(task))
        calls=[c for c in world.calls[offset:] if c[-1]=='resolve']
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][1],str(Path(pwd.getpwuid(os.getuid()).pw_dir)/'.agents/skills/herdr/caller-context.py'))
        for bad in [dict(verified=False),dict(method='copied-json')]:
            original=copy.deepcopy(world.proof);world.proof.update(bad)
            self.assertIn('refused',self.authorization(task))
            world.proof=original
        with patch.dict(os.environ,COS_CALLER_CONTEXT='/copied/proof.py'):
            self.assertIn('refused',self.authorization(task))
        before=self.creates(world)
        with patch.dict(os.environ,HERDR_PANE_ID='w1:p1',HC_TERMINAL_ID='t1'):
            original=world.proof;world.proof={}
            self.assertIn('refused',self.authorization(task));world.proof=original
        self.assertEqual(self.creates(world),before)

    def test_worker_receipt_task_attempt_role_and_group_association(self):
        import placement
        world,task,worker=self.live_worker()
        record=tasks.read_task(self.root,task); member=record['attempts'][-1]['placement']
        target=member['target']; snapshot=placement.native_identity(target,member['pane'])
        self.assertEqual(placement.verify_attempt_worker(self.root,record,snapshot,target),snapshot)
        for field,value in [('id','b'*16),('number',2)]:
            bad=copy.deepcopy(record)
            if field=='id': bad['id']=value
            else: bad['attempts'][-1]['number']=value
            with self.assertRaises(ValueError): placement.verify_attempt_worker(self.root,bad,snapshot,target)
        registry=placement.read_registry(self.root)
        original=copy.deepcopy(registry)
        for field,value in [('role','helper'),('creator_owner','/foreign#w1:p9')]:
            bad=copy.deepcopy(record); bad['attempts'][-1]['placement'][field]=value
            registry=copy.deepcopy(original);registry['groups'][member['group_key']]['members'][0][field]=value
            placement.save_registry(self.root,registry)
            with self.assertRaises(ValueError): placement.verify_attempt_worker(self.root,bad,snapshot,target)
        placement.save_registry(self.root,original)
        for field,value in [('task_id','b'*16),('attempt',2),('role','helper'),('creator_owner','/foreign#w1:p9')]:
            registry=copy.deepcopy(original);registry['groups'][member['group_key']]['members'][0][field]=value
            placement.save_registry(self.root,registry)
            with self.assertRaises(ValueError): placement.verify_attempt_worker(self.root,record,snapshot,target)
        placement.save_registry(self.root,original)

    def test_helper_native_worker_fields_and_exact_proof(self):
        import placement
        for route in ['herdr1','hc']:
            world,task,worker=self.fresh_worker('native-'+route,route)
            record=tasks.read_task(self.root,task);member=record['attempts'][-1]['placement'];target=member['target']
            snapshot=placement.native_identity(target,member['pane'])
            proof=world.worker_proof
            self.assertEqual(placement.verify_attempt_worker(self.root,record,snapshot,target,proof),snapshot)
            fields=[('pane','foreign'),('terminal_id','foreign'),('workspace_id','foreign'),
                    ('tab_id','foreign'),('name','foreign')]
            if route=='hc': fields += [('core_id','foreign'),('created_ms',0),('pid',999)]
            else: fields += [('kind','claude')]
            for field,value in fields:
                bad=copy.deepcopy(snapshot);bad[field]=value
                with self.assertRaises(ValueError): placement.verify_attempt_worker(self.root,record,bad,target,proof)
            bad=copy.deepcopy(snapshot);bad['foreground']['program']='vim'
            with self.assertRaises(ValueError): placement.verify_attempt_worker(self.root,record,bad,target,proof)
            proof_fields=([('method','foreground-ancestry'),('server','other'),('terminal_id','t999'),('owner','hc:fixture#t999')]
                if route=='hc' else [('session','other'),('socket','/other'),('pane_id','w1:p999')])
            for field,value in proof_fields:
                bad=dict(proof,**{field:value})
                with self.assertRaises(ValueError): placement.verify_attempt_worker(self.root,record,snapshot,target,bad)
            if route=='hc':
                for key in member['labels']:
                    bad=copy.deepcopy(snapshot);bad['labels'][key]='foreign'
                    with self.assertRaises(ValueError): placement.verify_attempt_worker(self.root,record,bad,target,proof)

    def rewrite_authority(self,task,reference,change):
        import placement,hashlib
        body=json.loads(Path(reference['path']).read_text());change(body)
        placement.write_json(reference['path'],body)
        reference['sha256']=hashlib.sha256(Path(reference['path']).read_bytes()).hexdigest()
        record=tasks.read_task(self.root,task)
        record['attempts'][-1]['helper_authority']=reference
        tasks.save_task(self.root,record)

    def test_attestation_each_binding_and_active_reference(self):
        fields=[('task_id','b'*16),('attempt',9),('nonce','f'*16),('issuer_owner','/foreign#w1:p1'),
                ('owner_epoch','foreign'),('group_key','f'*64),('purpose','cleanup'),('version',2),
                ('allowed_operations',['cleanup'])]
        for index,(field,value) in enumerate(fields):
            world,task,worker=self.fresh_worker('binding-'+str(index),placed=False)
            issued=self.helper_call(task,command='helper-delegate')['authority']
            world.proof=world.worker_proof
            self.assertIn('context',self.authorization(task))
            self.rewrite_authority(task,issued,lambda body:body.update({field:value}))
            self.assertIn('refused',self.authorization(task),(field,value))
            self.assertEqual(self.creates(world),[])
        world,task,worker=self.fresh_worker('active-ref',placed=False)
        old=self.helper_call(task,command='helper-delegate')['authority']
        new=self.helper_call(task,command='helper-delegate')['authority']
        self.assertNotEqual(old,new)
        world.proof=world.worker_proof
        context=self.authorization(task)['context']
        current=tasks.read_task(self.root,task);current['attempts'][-1]['helper_authority']=old
        tasks.save_task(self.root,current)
        with self.assertRaises(ValueError): context.recheck()

    def test_attestation_owner_epoch_away_and_back_and_no_environment_dump(self):
        world,task,worker=self.live_worker(placed=False)
        issued=self.helper_call(task,command='helper-delegate')['authority']
        body=json.loads(Path(issued['path']).read_text())
        self.assertEqual(body['historical']['core_id'],None)
        self.assertFalse(body['historical_presence']['core_id'])
        self.assertNotIn('PATH=',Path(issued['path']).read_text())
        self.assertNotIn('foreground_argv',Path(issued['path']).read_text())
        current=tasks.read_task(self.root,task)
        current['history'] += [dict(handoff=dict(**{'from':self.owner,'to':'/fixture/socket#w1:p9'})),
                               dict(handoff=dict(**{'from':'/fixture/socket#w1:p9','to':self.owner}))]
        tasks.save_task(self.root,current)
        world.proof=world.worker_proof
        self.assertIn('refused',self.helper_call(task))
        self.assertEqual(self.creates(world),[])

    def test_worker_cannot_issue_controller_authority_even_with_inconsistent_hc_owner_field(self):
        world,task,worker=self.live_worker('hc',False)
        proof=copy.deepcopy(world.controller_proof)
        proof['owner']=world.worker_proof['owner']
        world.proof=proof
        self.assertIn('refused',self.helper_call(task,'hc','helper-delegate'))
        self.assertNotIn('helper_authority',tasks.read_task(self.root,task)['attempts'][-1])
        self.assertEqual(list((self.root/task).glob('helper-authority-*')),[])

    def test_hc_approved_recipe_and_payload_retry(self):
        world,task,worker=self.live_worker('hc')
        path=self.root/task/'helper-launch.json'
        path.write_text(json.dumps(dict(argv=['codex','--no-daemon','-m','helper-model','helper prompt'],
            env_set={'PATH':'/controller/path'},env_unset=[],cwd=str(self.repo))))
        options=('--kind','codex','--agent-name','helper','--launch-file',str(path))
        world.proof=world.worker_proof
        self.assertIn('refused',self.helper_call(task,'hc',extra=options))
        world.proof=world.controller_proof
        self.assertIn('authority',self.helper_call(task,'hc','helper-delegate',
            extra=('--ordinal','1',*options)))
        world.proof=world.worker_proof
        result=self.helper_call(task,'hc',extra=options)
        self.assertIn('helper',result,result)
        helper=result['helper']; self.assertTrue(result['process_created'])
        self.assertIn('PATH=/controller/path',world.terminals[helper['pane']]['argv'])
        before=self.creates(world)
        self.assertTrue(self.helper_call(task,'hc',extra=options).get('already_open'))
        self.assertEqual(self.creates(world),before)
        for changed in [('--kind','claude','--agent-name','helper','--launch-file',str(path)),
                        ('--kind','codex','--agent-name','other','--launch-file',str(path))]:
            self.assertIn('refused',self.helper_call(task,'hc',extra=changed))
        path.write_text(path.read_text()+' ')
        self.assertIn('refused',self.helper_call(task,'hc',extra=options))
        self.assertEqual(self.creates(world),before)

    def test_visual_failures_hc_exclusion_and_explicit_ordinal(self):
        import placement
        world,task,worker=self.live_worker()
        world.proof=world.worker_proof
        before=self.creates(world)
        for message in ['expired','preconsumed','wrong session','duplicate','replaced occupant']:
            def failed(action): raise ValueError(message)
            with patch.object(placement,'_helper_resolver',failed):
                self.assertIn('refused',self.helper_call(task,extra=('--caller-proof','visual')))
            self.assertEqual(self.creates(world),before)
        self.assertIn('refused',self.helper_call(task,ordinal=None))
        self.assertNotIn('helpers',tasks.read_task(self.root,task)['attempts'][-1])
        world,task,worker=self.fresh_worker('hc-visual','hc')
        world.proof=world.worker_proof; actions=[]
        def resolver(action): actions.append(action);return copy.deepcopy(world.proof)
        with patch.object(placement,'_helper_resolver',resolver):
            self.assertIn('refused',self.helper_call(task,'hc',extra=('--caller-proof','visual')))
        self.assertEqual(actions,[])

    def test_controller_helper_before_binding_and_retry_payload_match(self):
        world=self.world();task=self.task()
        first=self.helper_call(task,credentials=False)
        self.assertIn('helper',first,first)
        before=self.creates(world)
        self.assertTrue(self.helper_call(task,credentials=False).get('already_open'))
        self.assertIn('refused',self.helper_call(task,credentials=False,extra=('--agent-name','changed')))
        self.assertIn('refused',self.helper_call(task,credentials=False,extra=('--kind','codex','--agent-name','helper')))
        self.assertEqual(self.creates(world),before)

    def test_hc_individual_finished_prune_preserves_anchor_and_foreign_tabs(self):
        world=self.world('hc');task=self.task('hc')
        member=copy.deepcopy(self.open(task,'hc')['placement'])
        owned=world.doc['spaces'][1]
        foreign=dict(id='owner-added',name='User',root=dict(id='user-root',type='block',content=dict(mod='viewer')))
        owned['tabs'].append(foreign)
        original_owner=copy.deepcopy(world.doc['spaces'][0])
        current=tasks.read_task(self.root,task);current['state']='cancelled';tasks.save_task(self.root,current)
        args=tasks.parser().parse_args(['placement-prune',task,'--owner',self.owner,'--hc-session','fixture'])
        with self.assertRaises(ValueError):tasks.run(args,self.root)
        world.terminals[member['pane']]['state']='finished'
        result=tasks.run(args,self.root)
        self.assertEqual(result['retained_anchor'],world.doc['spaces'][1]['tabs'][0]['root']['children'][0]['content']['terminal'])
        self.assertEqual(world.doc['spaces'][0],original_owner)
        self.assertEqual(world.doc['spaces'][1]['tabs'][-1],foreign)
        self.assertEqual(len(world.doc['spaces'][1]['tabs']),2)
        self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['placement'],member)
        calls=len([c for c in world.calls if c[:2]==['rpc','doc.set']])
        self.assertTrue(tasks.run(args,self.root)['publication']['already_pruned'])
        self.assertEqual(len([c for c in world.calls if c[:2]==['rpc','doc.set']]),calls)
        self.assertFalse(any('kill' in c or 'rm' in c or 'close' in c or 'stop' in c for c in world.calls))

    def test_retirable_and_placement_prune_share_their_refusals(self):
        """B1 (review e11d7ad4783b4811): on a real hc placement, tasks.py retirable lists the worker for
        retirement only while placement-prune's own preconditions pass, and names the same refusal."""
        import placement
        world=self.world('hc');task=self.task('hc')
        member=copy.deepcopy(self.open(task,'hc')['placement'])
        current=tasks.read_task(self.root,task);current['state']='cancelled';tasks.save_task(self.root,current)
        world.terminals[member['pane']].update(keep=False,status={'state':'done'})
        def found(terminal):  # the argv root allow-list has its own tests (test_retirable T14)
            if terminal.get('address')!=member['pane']: return None
            return dict(root=self.root,task=tasks.read_task(self.root,task))
        def row():
            with patch.object(tasks,'worker_ledger_record',found):
                rows=[r for r in tasks.retirable(self.owner,'fixture')['terminals'] if r['address']==member['pane']]
            self.assertEqual(len(rows),1,rows);return rows[0]
        before=len(world.calls)
        self.assertEqual(row()['class'],'retire-now')
        writes=[c for c in world.calls[before:] if c[:2]==['rpc','doc.set'] or (c[0]=='hc' and c[1] not in ('server','ls','get'))]
        self.assertEqual(writes,[])
        registry=placement.read_registry(self.root)
        group=registry['groups'][member['group_key']]
        group['generation']+=1;placement.save_registry(self.root,registry)
        world.terminals[member['pane']]['state']='finished'
        args=tasks.parser().parse_args(['placement-prune',task,'--owner',self.owner,'--hc-session','fixture'])
        with self.assertRaises(ValueError) as refused:tasks.run(args,self.root)
        blocked=row()
        self.assertEqual(blocked['class'],'gate-blocked:prune')
        self.assertIn(str(refused.exception),blocked['prune_refusal'])
        self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['placement'],member)

    def test_finished_anchor_is_never_pruned_as_an_ordinary_member(self):
        import placement
        world,task,worker=self.live_worker('hc');backend=self.authorization(task,'hc')['backend']
        member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        group=placement.read_registry(self.root)['groups'][member['group_key']];anchor=group['anchor']
        world.terminals[anchor['pane']]['state']='finished';before=copy.deepcopy(world.doc)
        with self.assertRaises(ValueError):backend.prune_finished(group,anchor)
        self.assertEqual(world.doc,before)

    def test_retirement_gate_table(self):
        """T1: placement-prune and tasks.py retirable share one gate; each prune refusal is one row."""
        import placement
        def record(state, attempt_change=None, drop=(), **task_change):
            attempt = dict(number=1, requested_model='opus', observed_model='claude-opus-5-5',
                           effort='high', observed_effort='high', native_session=None,
                           observed_session='0bd6908c-fed8-4dd0-9956-8ce05d7f695b',
                           placement=dict(target=dict(route='hc'), role='worker', pane='t9'),
                           helpers=[dict(ordinal=1, placement=dict(target=dict(route='hc'), role='helper', pane='t8'))])
            attempt.update(attempt_change or {})
            for key in drop:
                attempt.pop(key)
            task = dict(id='0123456789abcdef', state=state, envelope_receipt='abee6ffdab344386',
                        worker_settled=True, attempts=[attempt])
            task.update(task_change)
            return task
        refusals = [
            ('running is not complete', record('running'), None, 'state'),
            ('starting is not complete', record('starting'), None, 'state'),
            ('queued is not complete', record('queued'), None, 'state'),
            ('reviewing without a received envelope', record('reviewing', envelope_receipt=None), None, 'receive'),
            ('reviewing with another observed model', record('reviewing', {'observed_model': 'claude-sonnet-5-5'}), None, 'observe'),
            ('reviewing never observed', record('reviewing', {'observed_model': None}), None, 'observe'),
            ('reviewing with another observed effort', record('reviewing', {'observed_effort': 'low'}), None, 'observe'),
            ('needs-user not settled', record('needs-user', worker_settled=False), None, 'settle'),
            ('needs-user without a native UUID', record('needs-user', {'observed_session': 'not-a-session'}), None, 'settle'),
            ('no placement', record('accepted', drop=('placement',)), None, 'placement'),
            ('placement on another route', record('accepted', {'placement': dict(target=dict(route='herdr1'), role='worker')}), None, 'placement'),
            ('anchor allocation', record('cancelled', {'placement': dict(target=dict(route='hc'), role='anchor')}), None, 'placement'),
            ('helper ordinal not recorded', record('accepted'), 2, 'placement'),
        ]
        for name, task, ordinal, reason in refusals:
            with self.subTest(refused=name):
                with self.assertRaises(placement.RetirementRefused) as caught:
                    placement.retirement_gate(task, tasks.model_matches, ordinal)
                self.assertEqual(caught.exception.reason, reason)
        passes = [('reviewing, received and observed', record('reviewing'), None, 't9'),
                  ('settled needs-user', record('needs-user'), None, 't9'),
                  ('accepted', record('accepted'), None, 't9'),
                  ('cancelled', record('cancelled'), None, 't9'),
                  ('recorded helper', record('accepted'), 1, 't8')]
        for name, task, ordinal, pane in passes:
            with self.subTest(passes=name):
                self.assertEqual(placement.retirement_gate(task, tasks.model_matches, ordinal)['placement']['pane'], pane)

    def test_saved_machine_cwd_receipt_and_no_local_fallback(self):
        world=self.world();task=self.task(kind='claude')
        result=self.open(task,session='remote',extra=('--machine','machine-id','--remote-cwd','/trusted/cos-'+task+'-1'))
        member=result['placement']
        self.assertTrue(member['pane'].startswith('machine:machine-id#'))
        self.assertEqual(member['cwd'],'/trusted/cos-'+task+'-1')
        create=[c for c in self.creates(world) if c[0]=='herdr']
        self.assertEqual(len(create),2)
        self.assertEqual(create[0][create[0].index('--cwd')+1],'/trusted')
        self.assertEqual(create[1][create[1].index('--cwd')+1],member['cwd'])
        self.assertTrue(all(c[1:3]==['--machine','machine-id'] for c in create))
        self.assertFalse(any('COS_' in value for c in create for value in c if '=' in value))
        self.assertTrue(self.open(task,session='remote',extra=('--machine','machine-id','--remote-cwd',member['cwd']))['already_open'])
        before=self.creates(world)
        with self.assertRaises(ValueError):self.open(self.task(kind='claude'),extra=('--machine','wrong','--remote-cwd','/trusted/cos-other'))
        self.assertEqual(self.creates(world),before)
        codex=self.task()
        with self.assertRaisesRegex(ValueError, 'remote Codex'):
            self.open(codex,session='remote',extra=('--machine','machine-id','--remote-cwd','/trusted/cos-'+codex+'-1'))
        self.assertEqual(self.creates(world),before)

    def test_displaced_group_requires_explicit_reconciliation_before_new_generation(self):
        import placement
        world,task,worker=self.live_worker()
        original=copy.deepcopy(tasks.read_task(self.root,task)['attempts'][-1]['placement'])
        worker.update(pane_id='w1:p99',workspace_id='w1',tab_id='w1:t1',agent_status='idle')
        world.tabs[original['workspace_id']]=[t for t in world.tabs[original['workspace_id']] if t['tab_id']!=original['tab_id']]
        with self.assertRaises(ValueError):self.open(task)
        other=self.task(); before=self.creates(world)
        with self.assertRaises(ValueError):self.open(other)
        self.assertEqual(self.creates(world),before)
        evidence=self.root/task/'reconciled.txt';evidence.write_text('Controller inspected native identity and received the result.')
        argv=['group-reconcile','--owner',self.owner,'--herdr-session','fixture',
            '--group-key',original['group_key'],'--generation','1','--evidence',str(evidence)]
        choices=tasks.parser()._subparsers._group_actions[0].choices
        self.assertIn('group-reconcile',choices)
        args=tasks.parser().parse_args(argv)
        with self.assertRaises(ValueError):tasks.run(args,self.root)
        current=tasks.read_task(self.root,task);current['state']='running';tasks.save_task(self.root,current)
        envelope=self.root/task/'envelope-1.json'
        envelope.write_text(json.dumps(dict(task_id=task,attempt=1,status='done',summary='fixture',
            artifacts=[str(evidence)],criteria=[dict(criterion='fixture',status='pass',evidence=str(evidence))],open_questions=[])))
        tasks.run(tasks.parser().parse_args(['receive',task,'--owner',self.owner,'--file',str(envelope)]),self.root)
        result=tasks.run(args,self.root)
        self.assertTrue(result['reconciled'])
        self.assertEqual(self.creates(world),before)
        reopened=self.open(other)['placement']
        self.assertEqual(reopened['generation'],2)
        group=placement.read_registry(self.root)['groups'][original['group_key']]
        self.assertEqual(group['history'][0]['state'],'displaced')
        self.assertEqual(worker['pane_id'],'w1:p99')
        self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['placement'],original)
        with self.assertRaises(ValueError):self.open(task)
        self.assertFalse(any('close' in c or 'move' in c or 'kill' in c for c in world.calls))

    def test_delegated_placed_worker_and_controller_share_group(self):
        for route in ['herdr1','hc']:
            with self.subTest(route=route):
                patch.stopall(); self.root=Path(self.tmp.name)/route; self.root.mkdir(mode=0o700)
                world,task,worker=self.live_worker(route)
                original=copy.deepcopy(tasks.read_task(self.root,task)['attempts'][-1]['placement'])
                world.proof=world.worker_proof
                result=self.helper_call(task,route)
                self.assertIn('helper',result,result)
                helper=result['helper']['placement']
                self.assertEqual(helper['workspace_id'],original['workspace_id'])
                self.assertNotEqual(helper['tab_id'],original['tab_id'])
                self.assertEqual(helper['creator_owner'],self.owner)
                self.assertTrue(result['helper']['helper_audit'])
                audit=json.loads(Path(result['helper']['helper_audit']['path']).read_text())
                self.assertIsInstance(audit['worker_receipt'],dict)
                self.assertEqual(audit['worker_receipt']['sha256'],original['creation_sha256'])
                self.assertEqual(audit['worker_receipt']['path'],original['creation_receipt'])
                self.assertEqual(audit['worker']['pane'],original['pane'])
                repeat=self.helper_call(task,route)
                self.assertTrue(repeat.get('already_open'),repeat)
                self.assertEqual(repeat['helper']['placement'],helper)
                self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['placement'],original)
                if route=='hc': self.assertEqual(world.terminals[helper['pane']]['parent'],'t1')

    def test_delegated_legacy_requires_controller_attestation(self):
        for route in ['herdr1','hc']:
            with self.subTest(route=route):
                patch.stopall(); self.root=Path(self.tmp.name)/route; self.root.mkdir(mode=0o700)
                world,task,worker=self.live_worker(route,False)
                binding=copy.deepcopy(tasks.read_task(self.root,task)['attempts'][-1])
                world.proof=world.worker_proof
                import placement
                with self.assertRaises(ValueError):placement.helper_authority(self.root,tasks.read_task(self.root,task))
                self.assertIn('refused',self.helper_call(task,route))
                self.assertEqual(self.creates(world),[])
                self.assertNotIn('helpers',tasks.read_task(self.root,task)['attempts'][-1])
                self.assertIn('refused',self.helper_call(task,route,'helper-delegate'))
                world.proof=world.controller_proof
                authority=self.helper_call(task,route,'helper-delegate')
                self.assertIn('authority',authority,authority)
                self.assertEqual(self.creates(world),[])
                self.rewrite_authority(task,authority['authority'],lambda body:body.update(issued_at='1970-01-01T00:00:00Z'))
                world.proof=world.worker_proof
                result=self.helper_call(task,route)
                self.assertIn('helper',result,result)
                current=tasks.read_task(self.root,task)['attempts'][-1]
                self.assertEqual(current['pane'],binding['pane'])
                self.assertNotIn('placement',current)
                self.assertEqual(len(self.creates(world)),2)

    def test_delegated_proof_and_current_attempt_precede_reservation(self):
        world,task,worker=self.live_worker()
        world.proof=world.worker_proof
        before=tasks.read_task(self.root,task)
        calls=self.creates(world)
        for extra in [('--attempt','2'),('--nonce','0'*16)]:
            result=self.helper_call(task,extra=extra)
            self.assertIn('refused',result)
            self.assertEqual(tasks.read_task(self.root,task),before)
            self.assertEqual(self.creates(world),calls)
        world.proof['verified']=False
        self.assertIn('refused',self.helper_call(task))
        world.proof['verified']=True
        with patch.dict(os.environ,COS_CALLER_CONTEXT='/copied/proof.py'):
            self.assertIn('refused',self.helper_call(task))
        self.assertEqual(tasks.read_task(self.root,task),before)
        self.assertIn('helper',self.helper_call(task))

    def test_delegated_identity_race_before_side_effect_creates_nothing(self):
        import placement
        world,task,worker=self.live_worker()
        world.proof=world.worker_proof
        calls=self.creates(world)
        before=tasks.read_task(self.root,task)
        def resolver(action):
            worker['terminal_id']='replacement'
            return copy.deepcopy(world.proof)
        with patch.object(placement,'_helper_resolver',resolver):
            self.assertIn('refused',self.helper_call(task))
        self.assertEqual(self.creates(world),calls)
        self.assertEqual(tasks.read_task(self.root,task),before)

    def test_delegation_is_helper_only_and_visual_is_allocator_owned(self):
        import placement
        world,task,worker=self.live_worker()
        world.proof=world.worker_proof
        self.assertTrue(callable(getattr(placement,'authorize_helper_caller',None)))
        args=tasks.parser().parse_args(['helper-open',task,'--owner',self.owner,'--herdr-session','fixture',
            '--attempt','1','--nonce',tasks.read_task(self.root,task)['attempts'][-1]['nonce'],'--ordinal','1'])
        for action in ['worker-open','bind','containers','handoff','cleanup','helper-delegate']:
            with self.assertRaises(ValueError):
                placement.authorize_helper_caller(self.root,tasks.read_task(self.root,task),args,action)
        actions=[]
        def visual(action):
            actions.append(action)
            proof=copy.deepcopy(world.proof); proof['method']='session-visual-challenge'
            return proof
        with patch.object(placement,'_helper_resolver',visual):
            result=self.helper_call(task,extra=('--caller-proof','visual'))
            self.assertIn('helper',result,result)
        self.assertEqual(actions,['verify'])

    def test_worker_open_parser_preserves_native_target(self):
        choices = tasks.parser()._subparsers._group_actions[0].choices
        self.assertIn('worker-open', choices)
        args = tasks.parser().parse_args(['worker-open', 'a'*16, '--owner', self.owner,
                                          '--herdr-session', 'fixture'])
        self.assertEqual(args.herdr_session, 'fixture')
        self.assertIsNone(args.hc_session)

    def test_group_full_key_and_controller_space_exclusion(self):
        import placement
        world=self.world();member=self.open(self.task())['placement']
        backend=placement.adapter(self.owner,tasks.parser().parse_args(['worker-open',member['task_id'],
            '--owner',self.owner,'--herdr-session','fixture']))
        registry=placement.read_registry(self.root);group=registry['groups'][member['group_key']]
        inventory=backend.inventory()
        self.assertEqual(placement.reconcile_group(self.root,registry,group,backend,inventory),'ready')
        for change in [lambda g:g.update(key='foreign'),
                       lambda g:g['target'].update(session='other')]:
            bad=copy.deepcopy(group);change(bad)
            with self.assertRaises(ValueError):placement.reconcile_group(self.root,registry,bad,backend,inventory)
        bad=copy.deepcopy(inventory);bad['panes']['w1:p1']['workspace_id']=group['workspace_id']
        with self.assertRaises(ValueError):placement.reconcile_group(self.root,registry,group,backend,bad)

    def test_endpoint_constructor_and_inventory_each_guard(self):
        import placement
        world=self.world();proof=copy.deepcopy(world.proof)
        placement.Herdr(self.owner,'fixture',None,proof).inventory()
        for field,value in [('socket','/foreign'),('session','other'),('pane_id','w1:p9')]:
            with self.assertRaises(ValueError):placement.Herdr(self.owner,'fixture',None,dict(proof,**{field:value}))
        for machine,session in [('wrong','remote'),('machine-id','wrong')]:
            with self.assertRaises(ValueError):placement.Herdr(self.owner,session,machine,proof)
        placement.Herdr(self.owner,'remote','machine-id',proof)
        backend=placement.Herdr(self.owner,'fixture',None,proof)
        target=dict(backend.target,socket_or_core='/foreign')
        with self.assertRaises(ValueError):placement.native_identity(target,'w1:p1')
        world.panes[0]['pane_id']='w1:p9'
        with self.assertRaises(ValueError):backend.inventory()
        patch.stopall();world=self.world('hc')
        backend=placement.Hc(self.owner,'fixture',None,world.proof)
        with patch.dict(os.environ,HC_SOCKET='/foreign'):
            with self.assertRaises(ValueError):placement.Hc(self.owner,'fixture',None,world.proof)
        world.core='replacement'
        with self.assertRaises(ValueError):backend.check_core()
        world.core='fixture-core';world.terminals['t1']['state']='finished'
        with self.assertRaises(ValueError):backend.check_core()

    def test_native_member_response_loss_never_duplicates(self):
        world=self.world();first=self.open(self.task())
        task=self.task();world.fail_after='tab'
        with self.assertRaises(ValueError):self.open(task)
        world.fail_after=None;before=self.creates(world)
        with self.assertRaises(ValueError):self.open(task)
        self.assertEqual(self.creates(world),before)
        self.assertEqual(first['placement']['workspace_id'],self.creates(world)[-1][self.creates(world)[-1].index('--workspace')+1])

    def test_locate_refuses_name_only_replacement(self):
        import placement
        world,task,worker=self.live_worker();member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        backend=self.authorization(task)['backend'];worker['terminal_id']='replacement'
        with self.assertRaises(ValueError):backend.locate(member,backend.inventory())
        self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['placement'],member)

    def test_settlement_location_refuses_moved_allocation(self):
        import placement
        world,task,worker=self.live_worker();record=tasks.read_task(self.root,task)['attempts'][-1]
        self.assertTrue(placement.settlement_location(self.root,record,worker))
        for field,value in [('pane_id','foreign'),('terminal_id','foreign'),('workspace_id','foreign'),('tab_id','foreign')]:
            self.assertFalse(placement.settlement_location(self.root,record,dict(worker,**{field:value})),field)

    def test_hc_launch_never_injects_parent_notes(self):
        world=self.world('hc');before=world.input
        try:self.open(self.task('hc'),'hc')
        except ValueError:pass
        self.assertEqual(world.input,before)
        self.assertTrue(all('--no-notify' in c for c in self.creates(world)))

    def test_helper_registration_each_allocation_association(self):
        import placement
        world,task,worker=self.live_worker();world.proof=world.worker_proof
        result=self.helper_call(task);self.assertIn('helper',result,result)
        helper=result['helper'];member=helper['placement']
        native=next(p for p in world.panes if p['pane_id']==helper['pane'])
        native.update(agent='codex',name='registered-helper',agent_status='idle',shell=False)
        record=tasks.read_task(self.root,task);backend=self.authorization(task)['backend']
        def verify(r=record,h=helper,pane=helper['pane'],terminal=helper['terminal_id'],kind='codex',name='registered-helper'):
            return placement.validate_binding(self.root,r,h,pane,terminal,kind,name,backend)
        verify()
        for field,value in [('id','b'*16),('number',2)]:
            bad=copy.deepcopy(record)
            if field=='id':bad['id']=value
            else:bad['attempts'][-1]['number']=value
            with self.assertRaises(ValueError):verify(r=bad)
        bad=copy.deepcopy(helper);bad['placement']['role']='worker'
        registry=placement.read_registry(self.root);saved=copy.deepcopy(registry)
        registry['groups'][member['group_key']]['members'][-1]['role']='worker';placement.save_registry(self.root,registry)
        with self.assertRaises(ValueError):verify(h=bad)
        placement.save_registry(self.root,saved)
        for kw in [dict(pane=worker['pane_id']),dict(terminal='foreign'),dict(kind='claude'),dict(name='foreign')]:
            with self.assertRaises(ValueError):verify(**kw)
        moved=copy.deepcopy(native);native.update(workspace_id='w1',tab_id='w1:t1')
        world.tabs[member['workspace_id']]=[t for t in world.tabs[member['workspace_id']] if t['tab_id']!=member['tab_id']]
        with self.assertRaises(ValueError):verify()
        self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['helpers'][0]['placement'],member)

    def test_receipt_path_hash_and_decoded_identity_each_condition(self):
        import placement,hashlib
        for route in ['herdr1','hc']:
            world,task,worker=self.fresh_worker('receipt-'+route,route)
            record=tasks.read_task(self.root,task)['attempts'][-1]['placement']
            backend=placement.receipt_adapter(record['target'])
            self.assertIsInstance(placement.validate_record(self.root,backend,record),dict)
            for field,value in [('creation_receipt',None),('creation_sha256',None),
                    ('creation_sha256','f'*64),('terminal_id','foreign'),('pane','foreign'),
                    ('workspace_id','foreign'),('tab_id','foreign'),('created_ms',999)]:
                bad=copy.deepcopy(record);bad[field]=value
                with self.assertRaises(ValueError,msg=(route,field)):
                    placement.validate_record(self.root,backend,bad)
            other=self.root/task/'other.json';other.write_bytes(Path(record['creation_receipt']).read_bytes())
            bad=dict(record,creation_receipt=str(other))
            with self.assertRaises(ValueError):placement.validate_record(self.root,backend,bad)
            link=Path(record['creation_receipt']);raw=link.read_bytes();link.unlink();link.symlink_to(other)
            with self.assertRaises(ValueError):placement.validate_record(self.root,backend,record)
            link.unlink();link.write_bytes(raw)
            foreign=Path(self.tmp.name)/('foreign-'+route+'.json');foreign.write_bytes(raw)
            with self.assertRaises(ValueError):placement.validate_record(self.root,backend,dict(record,creation_receipt=str(foreign)))
            raw_record=json.loads(raw)
            if route=='hc':
                for field,value in [('notify',True),('labels',{})]:
                    changed=dict(raw_record,**{field:value});link.write_text(json.dumps(changed))
                    bad=dict(record,creation_sha256=hashlib.sha256(link.read_bytes()).hexdigest())
                    with self.assertRaises(ValueError):placement.validate_record(self.root,backend,bad)
                link.write_bytes(raw)

    def test_anchor_each_native_identity_and_foreground_gate(self):
        import placement
        for route in ['herdr1','hc']:
            world=self.world(route);self.root=Path(self.tmp.name)/('anchor-'+route);self.root.mkdir(mode=0o700)
            self.open(self.task(route),route)
            group=next(iter(placement.read_registry(self.root)['groups'].values()))
            backend=placement.adapter(self.owner,tasks.parser().parse_args(['worker-open','0'*16,
                '--owner',self.owner,'--hc-session' if route=='hc' else '--herdr-session','fixture']))
            inventory=backend.inventory();anchor=group['anchor'];item=backend.locate(anchor,inventory)
            backend.anchor_ok(anchor,item)
            if route=='herdr1':world.panes.append(dict(pane_id='foreign',terminal_id='foreign',agent=None))
            fields=[('workspace_id','foreign'),('tab_id','foreign')]
            fields += ([('terminal_id','foreign'),('pane_id','foreign'),('agent','codex')]
                       if route=='herdr1' else [('state','finished'),('argv',['vim']),('pid',0),('status',{'state':'idle'}),('reported',True)])
            for field,value in fields:
                with self.assertRaises(ValueError,msg=(route,field)):
                    backend.anchor_ok(anchor,dict(item,**{field:value}))
            if route=='herdr1':
                original=world.native
                for process in [dict(shell_pid=1,foreground_processes=[dict(pid=1,argv=['zsh']),dict(pid=2,argv=['zsh'])]),
                        dict(shell_pid=0,foreground_processes=[dict(pid=0,argv=['zsh'])]),
                        dict(shell_pid=None,foreground_processes=[dict(pid=1,argv=['zsh'])]),
                        dict(shell_pid=1,foreground_processes=[dict(pid=2,argv=['zsh'])]),
                        dict(shell_pid=1,foreground_processes=[dict(pid=1,argv=['vim'])])]:
                    def native(argv,**kw):
                        if 'process-info' in argv:return {'result':{'process_info':process}}
                        return original(argv,**kw)
                    with patch.object(placement,'native',native):
                        with self.assertRaises(ValueError):backend.anchor_ok(anchor,item)
            else:
                with self.assertRaises(ValueError):backend.anchor_ok(anchor,dict(item,foreground=dict(item['foreground'],pid=999)))
                with self.assertRaises(ValueError):backend.anchor_ok(anchor,dict(item,pid=0,foreground=dict(item['foreground'],pid=0)))
                with self.assertRaises(ValueError):backend.anchor_ok(anchor,dict(item,argv=[item['argv'][0],'-f']))
            patch.stopall()

    def test_hc_verify_terminal_each_readback_gate(self):
        import placement
        world,task,worker=self.live_worker('hc')
        record=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        backend=self.authorization(task,'hc')['backend']
        backend.verify_terminal(record)
        original=copy.deepcopy(worker)
        cases=[('address','t999'),('created_ms',999),('notify',True),('parent','t999'),
               ('name','other'),('cwd','/other'),('argv',['vim']),('die_with_parent',True)]
        for field,value in cases:
            worker.clear();worker.update(original);worker[field]=value
            with self.assertRaises(ValueError,msg=field):backend.verify_terminal(record)
        worker.clear();worker.update(original)
        for key in record['labels']:
            worker['labels']=dict(original['labels']);worker['labels'][key]='foreign'
            with self.assertRaises(ValueError,msg=key):backend.verify_terminal(record)
        worker.clear();worker.update(original)
        for field,value in [('core_id','foreign'),('parent','foreign'),('expected_parent','foreign')]:
            with self.assertRaises(ValueError):backend.verify_terminal(dict(record,**{field:value}))

    def test_document_shapes_ownership_and_adopted_leaf(self):
        import placement
        world,task,worker=self.live_worker('hc');backend=self.authorization(task,'hc')['backend']
        member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        group=placement.read_registry(self.root)['groups'][member['group_key']]
        original=copy.deepcopy(world.doc);tree=original['spaces'][1]['tabs'][1]
        tree['root']['children'][0]['id']='actual-app-pane'
        intended=backend.intent(original,group,member)
        self.assertEqual(member['doc_pane'],'actual-app-pane')
        self.assertEqual(intended,original)
        for bad in [[],{},dict(spaces='wrong'),dict(spaces=[{}]),
                dict(spaces=[original['spaces'][0],original['spaces'][0]]),
                dict(original,spaces=[dict(original['spaces'][0],tabs=[tree,tree])]),
                dict(original,unknown='x'*(1024*1024))]:
            with self.assertRaises(ValueError):placement.document_shape(bad)
        duplicate=copy.deepcopy(original);duplicate['spaces'][1]['tabs'][1]['root']['children'][0]['content']['terminal']='t1'
        with self.assertRaises(ValueError):placement.document_shape(duplicate)
        for change in [lambda tab:tab['root'].update(type='column'),
                lambda tab:tab['root']['children'].append(copy.deepcopy(tab['root']['children'][0])),
                lambda tab:tab['root']['children'][0].update(type='mod'),
                lambda tab:tab['root']['children'][0]['content'].update(mod='foreign'),
                lambda tab:tab['root']['children'][0].pop('id')]:
            bad=copy.deepcopy(tree);change(bad)
            with self.assertRaises(ValueError):placement.owned_tab(bad)
        bad=copy.deepcopy(original);bad['spaces'][1]['tabs'][1]['root']['children'][0]['content']['terminal']='t999'
        with self.assertRaises(ValueError):backend.intent(bad,group,member)
        bad=copy.deepcopy(original);bad['spaces'][1]['tabs'][0]['id']='foreign-tab'
        with self.assertRaises(ValueError):backend.intent(bad,group,member)
        moved=copy.deepcopy(original);tab=moved['spaces'][1]['tabs'].pop();moved['spaces'][0]['tabs'].append(tab)
        with self.assertRaises(ValueError):backend.intent(moved,group,member)
        self.assertEqual(world.doc['spaces'][0],original['spaces'][0])

    def test_preview_foreign_controller_foreground_and_incomplete_inventory(self):
        import placement
        world=self.world();first=self.open(self.task())['placement'];wid=first['workspace_id']
        self.settled_fixture(first)
        world.panes=[p for p in world.panes if p['pane_id']!=first['pane']]
        world.tabs[wid]=[t for t in world.tabs[wid] if t['tab_id']!=first['tab_id']]
        self.assertEqual(len(self.preview()['candidates']),1)
        anchor=next(p for p in world.panes if p['workspace_id']==wid)
        original=copy.deepcopy(world.panes);tabs=copy.deepcopy(world.tabs)
        for pane in [dict(workspace_id=wid,tab_id=anchor['tab_id'],pane_id='w1:p90',terminal_id='foreign'),
                     dict(workspace_id=wid,tab_id=anchor['tab_id'],pane_id='w1:p1',terminal_id='controller')]:
            world.panes=copy.deepcopy(original)
            if pane['pane_id']=='w1:p1':
                world.panes=[p for p in world.panes if p['pane_id']!='w1:p1']
                world.tabs['w1']=[]
            world.panes.append(pane)
            self.assertEqual(self.preview()['candidates'],[])
        world.panes=copy.deepcopy(original);world.tabs=copy.deepcopy(tabs)
        anchor=next(p for p in world.panes if p['workspace_id']==wid);anchor['shell']=False
        self.assertEqual(self.preview()['candidates'],[])
        world.panes=copy.deepcopy(original);world.tabs[wid].append(dict(tab_id='unlisted'))
        with self.assertRaises(ValueError):self.preview()
        world.tabs=tabs
        self.assertEqual(len(self.preview()['candidates']),1)
        self.handoff(self.task(),'/fixture/socket#'+anchor['pane_id'])   # the pane is now a controller's
        self.assertEqual(self.preview()['candidates'],[])
        self.assertFalse(any('close' in c or 'kill' in c or 'stop' in c for c in world.calls))

    def test_preview_refuses_a_space_whose_pane_a_ledger_record_claims(self):
        world=self.world();first=self.open(self.task())['placement'];wid=first['workspace_id']
        self.settled_fixture(first)
        world.panes=[p for p in world.panes if p['pane_id']!=first['pane']]
        world.tabs[wid]=[t for t in world.tabs[wid] if t['tab_id']!=first['tab_id']]
        anchor=next(p for p in world.panes if p['workspace_id']==wid)
        self.assertEqual(len(self.preview()['candidates']),1)
        controller_record=self.root/'controller-claim'/'task.json';controller_record.parent.mkdir()
        controller_record.write_text(json.dumps(dict(owner='/fixture/socket#'+anchor['pane_id'])))
        self.assertEqual(self.preview()['candidates'],[])
        controller_record.unlink()
        self.assertEqual(len(self.preview()['candidates']),1)
        self.assertFalse(any('close' in c or 'kill' in c or 'stop' in c for c in world.calls))

    def test_helper_stale_attempt_nonce_and_no_legacy_downgrade(self):
        world,task,worker=self.live_worker();world.proof=world.worker_proof
        self.assertIn('context',self.authorization(task))
        for overrides in [dict(attempt_number=0),dict(nonce='f'*16),dict(owner='/foreign#w1:p1')]:
            calls=copy.deepcopy(world.calls)
            self.assertIn('refused',self.authorization(task,overrides=overrides))
            self.assertEqual(world.calls,calls)
        record=tasks.read_task(self.root,task)
        record['attempts'][-1]['placement']['creation_sha256']='f'*64
        tasks.save_task(self.root,record)
        import placement
        with self.assertRaises(ValueError):placement.helper_authority(self.root,record)
        self.assertIn('refused',self.authorization(task))
        self.assertNotIn('helper_authority',tasks.read_task(self.root,task)['attempts'][-1])

    def test_helper_recheck_each_mutable_authority_and_native_identity(self):
        import placement
        cases=['owner','history','number','nonce','state','worker_settled','ended_at',
               'controller','worker','reference']
        for case in cases:
            world,task,worker=self.fresh_worker('recheck-'+case,placed=False)
            self.helper_call(task,command='helper-delegate');world.proof=world.worker_proof
            context=self.authorization(task)['context'];context.recheck()
            record=tasks.read_task(self.root,task)
            if case=='controller':world.panes[0]['terminal_id']='replacement'
            elif case=='worker':worker['terminal_id']='replacement'
            elif case=='reference':
                world.proof=world.controller_proof;self.helper_call(task,command='helper-delegate')
                world.proof=world.worker_proof
            else:
                if case=='owner':record['owner']='/fixture/socket#w1:p99'
                elif case=='history':record['history'].append(dict(handoff=dict(to=record['owner'])))
                elif case in {'number','nonce','ended_at'}:record['attempts'][-1][case]={'number':2,'nonce':'f'*16,'ended_at':'now'}[case]
                else:record[case]='reviewing' if case=='state' else True
                tasks.save_task(self.root,record)
            with self.assertRaises(ValueError,msg=case):context.recheck()

    def test_recheck_pins_original_owner_attempt_nonce_epoch(self):
        for field in ['owner','history','number','nonce']:
            world,task,worker=self.fresh_worker('pinned-'+field)
            context=self.authorization(task)['context']
            record=tasks.read_task(self.root,task)
            if field=='owner':
                record['owner']='/fixture/socket#w1:p9'
                import placement
                context.epoch=placement.owner_epoch(record)
            elif field=='history':record['history'].append(dict(handoff=dict(to=record['owner'])))
            elif field=='number':record['attempts'][-1]['number']=2;context.args.attempt_number=2
            else:record['attempts'][-1]['nonce']='f'*16;context.args.nonce='f'*16
            tasks.save_task(self.root,record)
            with self.assertRaises(ValueError):context.recheck()

    def test_handoff_requires_new_authority_and_keeps_original_receipts(self):
        import placement
        world,task,worker=self.live_worker();world.proof=world.worker_proof
        self.assertIn('helper',self.helper_call(task))
        record=tasks.read_task(self.root,task);member=copy.deepcopy(record['attempts'][-1]['placement'])
        raw=Path(member['creation_receipt']).read_bytes()
        new='/fixture/socket#w1:p9'
        world.panes.append(dict(world.panes[0],pane_id='w1:p9',terminal_id='successor'))
        record['owner']=new;record['history'].append(dict(handoff=dict(**{'from':self.owner,'to':new})))
        tasks.save_task(self.root,record);self.owner=new
        self.assertIn('refused',self.helper_call(task,ordinal=2))
        world.proof=dict(world.controller_proof,owner=new,pane_id='w1:p9')
        self.assertIn('authority',self.helper_call(task,command='helper-delegate'))
        world.proof=world.worker_proof
        result=self.helper_call(task,ordinal=2)
        self.assertIn('helper',result,result)
        self.assertNotEqual(result['helper']['placement']['group_key'],member['group_key'])
        self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['placement'],member)
        self.assertEqual(Path(member['creation_receipt']).read_bytes(),raw)

    def test_implicit_authority_each_creator_epoch_condition(self):
        import placement
        world,task,worker=self.live_worker();record=tasks.read_task(self.root,task)
        placement.helper_authority(self.root,record)
        for field in ['creator_owner','owner_epoch']:
            bad=copy.deepcopy(record);bad['attempts'][-1][field]='foreign'
            with self.assertRaises(ValueError):placement.helper_authority(self.root,bad)
        bad=copy.deepcopy(record);bad['attempts'][-1]['placement']['creator_owner']='foreign'
        with self.assertRaises(ValueError):placement.helper_authority(self.root,bad)

    def test_authority_reference_and_worker_receipt_each_condition(self):
        import placement
        world,task,worker=self.live_worker()
        reference=self.helper_call(task,command='helper-delegate')['authority']
        original=copy.deepcopy(tasks.read_task(self.root,task))
        placement.helper_authority(self.root,original)
        other=self.root/task/'other-authority.json';other.write_bytes(Path(reference['path']).read_bytes())
        for field,value in [('path',str(other)),('sha256','f'*64)]:
            record=copy.deepcopy(original);record['attempts'][-1]['helper_authority'][field]=value
            with self.assertRaises(ValueError):placement.helper_authority(self.root,record)
        path=Path(reference['path']);raw=path.read_bytes();path.unlink();path.symlink_to(other)
        with self.assertRaises(ValueError):placement.helper_authority(self.root,original)
        path.unlink();path.write_bytes(raw)
        for field,value in [('controller',dict(owner='foreign')),('worker_receipt',dict(path='foreign',sha256='foreign'))]:
            tasks.save_task(self.root,original)
            self.rewrite_authority(task,copy.deepcopy(reference),lambda body:body.update({field:value}))
            with self.assertRaises(ValueError):placement.helper_authority(self.root,tasks.read_task(self.root,task))
            path.write_bytes(raw)
        tasks.save_task(self.root,original)

    def test_worker_receipt_target_generation_and_group_provenance(self):
        import placement
        world,task,worker=self.live_worker();record=tasks.read_task(self.root,task)
        member=record['attempts'][-1]['placement'];target=member['target'];snapshot=placement.native_identity(target,member['pane'])
        registry=placement.read_registry(self.root)
        for field,value in [('key','foreign'),('creator_owner','foreign'),('target',dict(target,session='other'))]:
            bad=copy.deepcopy(registry);bad['groups'][member['group_key']][field]=value;placement.save_registry(self.root,bad)
            with self.assertRaises(ValueError):placement.verify_attempt_worker(self.root,record,snapshot,target)
        placement.save_registry(self.root,registry)
        bad=copy.deepcopy(record);bad['attempts'][-1]['placement']['generation']=99
        with self.assertRaises(ValueError):placement.verify_attempt_worker(self.root,bad,snapshot,target)
        bad=copy.deepcopy(record);bad['attempts'][-1]['pane']='foreign'
        with self.assertRaises(ValueError):placement.verify_attempt_worker(self.root,bad,snapshot,target)
        bad=copy.deepcopy(record);bad['attempts'][-1]['placement']['target']=dict(target,session='other')
        changed=copy.deepcopy(registry);changed['groups'][member['group_key']]['members'][0]['target']=bad['attempts'][-1]['placement']['target']
        placement.save_registry(self.root,changed)
        with self.assertRaises(ValueError):placement.verify_attempt_worker(self.root,bad,snapshot,target)
        placement.save_registry(self.root,registry)

    def test_requested_helper_target_and_worker_endpoint_exclusions(self):
        import placement
        from types import SimpleNamespace
        for route in ['herdr1','hc']:
            world,task,worker=self.fresh_worker('endpoint-'+route,route)
            record=tasks.read_task(self.root,task);target=record['attempts'][-1]['placement']['target']
            good=dict(hc_session='fixture' if route=='hc' else None,herdr_session='fixture' if route=='herdr1' else None,machine=None)
            self.assertEqual(placement.requested_target(record,SimpleNamespace(**good)),target)
            for changed in [dict(hc_session='other') if route=='hc' else dict(herdr_session='other'),dict(machine='machine-id')]:
                with self.assertRaises(ValueError):placement.requested_target(record,SimpleNamespace(**dict(good,**changed)))
            bad=copy.deepcopy(record);bad['attempts'][-1]['route']='herdr1' if route=='hc' else 'hc'
            other=dict(hc_session=None if route=='hc' else 'fixture',herdr_session='fixture' if route=='hc' else None,machine=None)
            with self.assertRaises(ValueError):placement.requested_target(bad,SimpleNamespace(**other))
            world.proof=world.worker_proof
            with patch.dict(os.environ,HC_SOCKET='/foreign') if route=='hc' else patch.dict(os.environ,unused='fixture'):
                if route=='hc':
                    self.assertIn('refused',self.authorization(task,route))
                    with self.assertRaises(ValueError):placement.native_identity(target,record['attempts'][-1]['pane'])
            if route=='hc':
                world.core='replacement';self.assertIn('refused',self.authorization(task,route))

    def test_helper_cli_inputs_cannot_authenticate_other_commands(self):
        import contextlib,io
        for command in [['worker-open','a'*16,'--herdr-session','fixture'],['bind','a'*16,'--pane','w1:p2'],
                        ['closable','--containers','--herdr-session','fixture'],['handoff','a'*16,'--to','/x#w1:p1']]:
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):tasks.parser().parse_args([*command,'--attempt','1','--nonce','a'*16,'--caller-proof','visual'])

    def test_recheck_after_allocator_proof_at_each_native_boundary(self):
        import placement
        for route in ['herdr1','hc']:
            for boundary in ['group','member','publish'] if route=='hc' else ['group','member']:
                for replacement in ['worker','controller']:
                    with self.subTest(route=route,boundary=boundary,replacement=replacement):
                        world,task,worker=self.fresh_worker('boundary-'+route+'-'+boundary+'-'+replacement,route,False)
                        self.helper_call(task,route,'helper-delegate');world.proof=world.worker_proof
                        auth=self.authorization(task,route);backend=auth['backend'];context=auth['context']
                        group=dict(name='fixture-group',workspace_id='fixture-space',key='key',cwd=str(self.root),members=[])
                        member=dict(role='helper',allocation_id='fixture-allocation',agent_name='helper',label='helper',
                            workspace_id='fixture-space',tab_id='fixture-tab',doc_pane='fixture-pane',cwd=str(self.root))
                        group['anchor']=dict(member,role='anchor')
                        if route=='herdr1' and boundary=='member':
                            world.spaces.append(dict(workspace_id='fixture-space',label='fixture-group'))
                            world.tabs['fixture-space']=[]
                        if boundary=='publish':
                            # Obtain an exactly identified shell first, then invalidate
                            # authority immediately before the document write.
                            raw=backend.create_group(group,str(self.root));anchor=group['anchor']
                            anchor.update(expected_parent='t1',kind='shell')
                            anchor['creation_receipt'],anchor['creation_sha256']=placement.receipt(self.root/task/'boundary-anchor.json',raw)
                            anchor.update(backend.capture_identity(raw,anchor))
                            member=anchor
                        if replacement=='controller':
                            if route=='herdr1':world.panes[0]['terminal_id']='replacement'
                            else:world.terminals['t1']['created_ms']+=1
                        elif route=='herdr1':worker['terminal_id']='replacement'
                        else:worker['created_ms']+=1
                        before=self.creates(world);sets=sum(c[:2]==['rpc','doc.set'] for c in world.calls)
                        with self.assertRaises(ValueError):
                            if boundary=='group':backend.create_group(group,str(self.root))
                            elif boundary=='member':backend.create_member(group,member,str(self.root),None)
                            else:backend.publish(group,member)
                        self.assertEqual(self.creates(world),before)
                        self.assertEqual(sum(c[:2]==['rpc','doc.set'] for c in world.calls),sets)

    def test_hc_publication_conflict_bound_direct(self):
        import placement
        world,task,worker=self.live_worker('hc');auth=self.authorization(task,'hc');backend=auth['backend']
        member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        group=placement.read_registry(self.root)['groups'][member['group_key']]
        before=self.creates(world);world.conflicts=3;offset=len(world.calls)
        with self.assertRaises(ValueError):backend.publish(group,member)
        self.assertEqual(sum(c[:2]==['rpc','doc.set'] for c in world.calls[offset:]),3)
        self.assertEqual(self.creates(world),before)

    def test_document_connection_core_controller_and_cas_receiving_checks(self):
        import placement
        try:world,task,worker=self.live_worker('hc')
        except ValueError:
            self.assertEqual(self.native_world.invalid_versions,[])
            self.assertEqual(self.native_world.invalid_names,[])
            self.fail('valid initial publication was refused')
        backend=self.authorization(task,'hc')['backend']
        connection=placement.Connect('fixture',backend.env)
        backend.attest_connection(connection)
        original=world.rpc
        for method,field,value in [('hello','core','foreign'),('terminal.get','address','t999'),('terminal.get','state','finished')]:
            def rpc(name,params):
                result=original(name,params)
                if name==method:result[field]=dict(id=value) if field=='core' else value
                return result
            with patch.object(placement.Connect,'request',lambda c,name,params:rpc(name,params)):
                with self.assertRaises(ValueError):backend.attest_connection(connection)
        member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        group=placement.read_registry(self.root)['groups'][member['group_key']]
        world.conflicts=2
        try:result=backend.publish(group,member)
        except ValueError:result=None
        self.assertEqual(world.invalid_versions,[])
        self.assertEqual(world.invalid_names,[])
        self.assertIsInstance(result,dict)

    def test_hc_timeout_mismatch_stays_ambiguous(self):
        import placement
        world,task,worker=self.live_worker('hc');backend=self.authorization(task,'hc')['backend']
        member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        group=placement.read_registry(self.root)['groups'][member['group_key']]
        world.doc['spaces'][1]['tabs']=world.doc['spaces'][1]['tabs'][:1]
        original=world.rpc;world.doc_timeout=True;before=self.creates(world)
        def rpc(method,params):
            saved=copy.deepcopy(world.doc)
            try:return original(method,params)
            except TimeoutError:world.doc=saved;raise
        with patch.object(placement.Connect,'request',lambda connection,method,params:rpc(method,params)):
            with self.assertRaises(ValueError):backend.publish(group,member)
        self.assertEqual(self.creates(world),before)
        self.assertIn(member['pane'],world.terminals)

    def test_connect_newline_protocol_namespace_and_bounds(self):
        import placement,time
        binary=self.root/'hc';log=self.root/'rpc.jsonl'
        binary.write_text('''#!/usr/bin/env python3
import json,os,sys,time
if sys.argv[1:]!=['connect','--session','fixture']:sys.exit(2)
for line in sys.stdin:
 request=json.loads(line)
 with open(os.environ['WIRE_LOG'],'a') as f:f.write(json.dumps(request)+'\\n')
 mode=os.environ.get('WIRE_MODE','ok')
 if mode=='timeout':time.sleep(1);continue
 if mode=='large':print(json.dumps(dict(id=request['id'],result='x'*(2*1024*1024+1))),flush=True);continue
 response=dict(jsonrpc='2.0',id=request['id'],result={'seen':request['method']})
 if mode=='identity':response['id']='unrequested'
 if mode=='conflict':response=dict(id=request['id'],error=dict(data=dict(kind='conflict')))
 print(json.dumps(response),flush=True)
''');binary.chmod(0o700)
        env=dict(os.environ,PATH=str(self.root)+':'+os.environ['PATH'],WIRE_LOG=str(log))
        with placement.Connect('fixture',env) as connection:
            self.assertEqual(connection.request('hello',{}),{'seen':'hello'})
            self.assertEqual(connection.request('doc.get',{'name':'herdr-app'}),{'seen':'doc.get'})
        requests=[json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([r['method'] for r in requests],['hello','doc.get'])
        self.assertEqual(len({r['id'] for r in requests}),2)
        for mode,error in [('identity',ValueError),('conflict',placement.Conflict),('large',ValueError),('timeout',TimeoutError)]:
            with placement.Connect('fixture',dict(env,WIRE_MODE=mode)) as connection:
                # Only the silent server needs a short limit; the others answer once Python has started.
                connection.deadline=time.monotonic()+(.25 if mode=='timeout' else 8)
                with self.assertRaises(error,msg=mode):connection.request('doc.get',{'name':'herdr-app'})

    def test_native_cli_response_is_bounded_before_use(self):
        import placement
        self.assertEqual(placement.native([sys.executable,'-c','print("{\\"ok\\":true}")']),{'ok':True})
        with self.assertRaisesRegex(ValueError,'exceeds'):
            placement.native([sys.executable,'-c','print("x"*(2*1024*1024+1))'],raw=True)

    def test_both_helper_brief_passages_execute(self):
        document=(Path(__file__).resolve().parents[1]/'references/brief.md').read_text()
        opens=re.findall(r'`(tasks.py helper-open TASK[^`]+)`',document)
        registrations=re.findall(r'`(tasks.py helper TASK[^`]+)`',document)
        self.assertEqual(len(opens),2);self.assertEqual(len(registrations),2)
        for index,(opening,registration) in enumerate(zip(opens,registrations)):
            world,task,worker=self.fresh_worker('brief-'+str(index));world.proof=world.worker_proof
            attempt=tasks.read_task(self.root,task)['attempts'][-1]
            tokens=dict(TASK=task,CONTROLLER_OWNER=self.owner,ATTEMPT='1',NONCE=attempt['nonce'],
                HELPER_ORDINAL='1',SESSION='fixture')
            def execute(text):
                argv=[tokens.get(token,token) for token in shlex.split(text)[1:]]
                return tasks.run(tasks.parser().parse_args(argv),self.root)
            result=execute(opening);helper=result['helper']
            self.assertNotEqual(helper['placement']['tab_id'],attempt['placement']['tab_id'])
            native=next(p for p in world.panes if p['pane_id']==helper['pane'])
            native.update(agent='codex',name='brief-helper',shell=False)
            tokens.update(RETURNED_PANE=helper['pane'],RETURNED_TERMINAL=helper['terminal_id'],KIND='codex',LIVE_NAME='brief-helper')
            execute(registration)
            self.assertEqual(tasks.read_task(self.root,task)['attempts'][-1]['helpers'][0]['agent'],'brief-helper')
            self.assertEqual(worker['pane_id'],attempt['pane'])

    def test_launch_environment_strips_inherited_and_profile_controller_targets(self):
        import placement
        world=self.world('hc');task=self.task('hc');record=tasks.read_task(self.root,task);attempt=record['attempts'][-1]
        plan=attempt['launch_plan'];plan['env_set'].update(COS_CONTROLLER_PANE='t1',COS_CONTROLLER_SESSION='fixture')
        tasks.save_task(self.root,record)
        with patch.dict(os.environ,COS_CONTROLLER_PANE='t1',COS_CONTROLLER_SESSION='fixture'):
            recipe=tasks.run(tasks.parser().parse_args(['launch-command',task,'--owner',self.owner,'--prompt','fixture']),self.root)
            for name in placement.CONTROLLER_ENV:
                self.assertNotIn(name,recipe['env_set']);self.assertIn(name,recipe['env_unset'])
            sanitized=placement.sanitized(dict(env_set={name:'old' for name in placement.CONTROLLER_ENV},env_unset=[]),record,attempt,self.root,True)
            for name in placement.CONTROLLER_ENV:
                self.assertNotIn(name,sanitized['env_set']);self.assertIn(name,sanitized['env_unset'])

    def test_actual_hook_and_brief_preserve_receiving_input(self):
        repo=Path(__file__).resolve().parents[6]
        command=['bash',str(repo/'cookbooks/claude-code/files/hooks/test-cos-worker-stop-notify.sh'),
                 str(repo/'cookbooks/claude-code/files/hooks/cos-worker-stop-notify.rb')]
        result=subprocess.run(command,cwd=repo,capture_output=True,text=True,timeout=90)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_actual_file_aware_watches(self):
        repo=Path(__file__).resolve().parents[6]
        command=['bash',str(repo/'cookbooks/claude-code/files/hooks/test-cos-worker-wait-loop.sh'),
                 str(Path(__file__).resolve().parents[1]/'references/herdr1-route.md')]
        # The harness also runs the W01/W06 documented-block tests; a mutated watch runs to its bounds.
        result=subprocess.run(command,cwd=repo,capture_output=True,text=True,timeout=300)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_exact_distribution_includes_allocator(self):
        repo=Path(__file__).resolve().parents[6]
        result=subprocess.run(['ruby',str(repo/'bin/test-claude-distribution')],cwd=repo,
                              capture_output=True,text=True,timeout=90)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_hc_recipe_each_preflight_binding(self):
        for case in ['missing','path','sha256','kind','agent_name']:
            world,task,worker=self.fresh_worker('recipe-'+case,'hc')
            path=self.root/task/'helper-launch.json'
            path.write_text(json.dumps(dict(argv=['codex','--no-daemon'],env_set={'PATH':'/controller/path'},env_unset=[],cwd=str(self.repo))))
            options=('--kind','codex','--agent-name','helper','--launch-file',str(path))
            ref=self.helper_call(task,'hc','helper-delegate',extra=('--ordinal','1',*options))['authority']
            if case=='missing':self.rewrite_authority(task,ref,lambda b:b['recipes'].clear())
            elif case=='path':self.rewrite_authority(task,ref,lambda b:b['recipes']['1'].update(path=str(path)+'-other'))
            elif case=='sha256':path.write_text(path.read_text()+' ')
            else:self.rewrite_authority(task,ref,lambda b:b['recipes']['1'].update({case:'other'}))
            world.proof=world.worker_proof;before=self.creates(world)
            self.assertIn('refused',self.helper_call(task,'hc',extra=options),case)
            self.assertEqual(self.creates(world),before)
            self.assertNotIn('helpers',tasks.read_task(self.root,task)['attempts'][-1])

    def test_displaced_reconcile_accepts_an_ended_attempt_only_with_its_settlement(self):
        import placement
        world,task,worker=self.live_worker();member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        backend=self.authorization(task)['backend'];group=placement.read_registry(self.root)['groups'][member['group_key']]
        session='33333333-3333-3333-3333-333333333333'
        def ledger(*argv):return tasks.run(tasks.parser().parse_args([argv[0],task,'--owner',self.owner,*argv[1:]]),self.root)
        # criteria ends the live attempt; the run it ended is then re-filed as a later attempt.
        self.assertEqual(ledger('criteria','--acceptance','changed','--note','owner','--end-attempt')['ended_attempt'],1)
        record=tasks.read_task(self.root,task);record['attempts'][0]['observed_session']=session
        record['attempts'].append(dict(record['attempts'][0],number=2,nonce='later'));record['attempts'][1].pop('placement')
        tasks.save_task(self.root,record)
        world.panes=[p for p in world.panes if p is not worker]
        world.tabs[member['workspace_id']]=[t for t in world.tabs[member['workspace_id']] if t['tab_id']!=member['tab_id']]
        with self.assertRaises(ValueError):placement.ledger_reconciled(self.root,member)
        with self.assertRaises(ValueError):placement.displaced_inventory(self.root,group,backend,backend.inventory())
        evidence=self.root/task/'no-background-work.txt';evidence.write_text('transcript inspected')
        ledger('settle','--attempt','1','--session-id',session,'--evidence',str(evidence),'--note','finished')
        self.assertEqual(tasks.read_task(self.root,task)['state'],'retry')
        placement.ledger_reconciled(self.root,member)
        self.assertTrue(placement.displaced_inventory(self.root,group,backend,backend.inventory()))
        # A settlement of another attempt never stands in for this member's.
        record=tasks.read_task(self.root,task);record['history'][-1]['settlement']['attempt']=2
        tasks.save_task(self.root,record)
        with self.assertRaises(ValueError):placement.ledger_reconciled(self.root,member)

    def test_displaced_reconcile_each_gate_and_absent_active_attempt(self):
        import placement
        world,task,worker=self.live_worker();member=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        backend=self.authorization(task)['backend'];group=placement.read_registry(self.root)['groups'][member['group_key']]
        before=self.creates(world)
        for change in [lambda t:t.update(envelope_receipt=None),
                lambda t:t['attempts'][-1]['placement'].update(terminal_id='foreign')]:
            record=tasks.read_task(self.root,task);change(record);tasks.save_task(self.root,record)
            with self.assertRaises(ValueError):placement.ledger_reconciled(self.root,member)
            record['attempts'][-1]['placement']=member;tasks.save_task(self.root,record)
        world.panes=[p for p in world.panes if p is not worker]
        saved_tabs=copy.deepcopy(world.tabs[member['workspace_id']])
        world.tabs[member['workspace_id']]=[t for t in saved_tabs if t['tab_id']!=member['tab_id']]
        with self.assertRaises(ValueError):placement.displaced_inventory(self.root,group,backend,backend.inventory())
        record=tasks.read_task(self.root,task);record['envelope_receipt']={'path':'received'};tasks.save_task(self.root,record)
        self.assertTrue(placement.displaced_inventory(self.root,group,backend,backend.inventory()))
        world.panes.append(worker);world.tabs[member['workspace_id']]=saved_tabs;worker['agent_status']='working'
        with self.assertRaises(ValueError):placement.displaced_inventory(self.root,group,backend,backend.inventory())
        worker['agent_status']='idle';self.assertTrue(placement.displaced_inventory(self.root,group,backend,backend.inventory()))
        evidence=self.root/task/'reconcile.txt';evidence.write_text('explicit receive inspection')
        group['state']='displaced';registry=placement.read_registry(self.root);registry['groups'][group['key']]=group;placement.save_registry(self.root,registry)
        args=tasks.parser().parse_args(['group-reconcile','--owner',self.owner,'--herdr-session','fixture',
            '--group-key',group['key'],'--generation','1','--evidence',str(evidence)])
        outside=self.root.parent/(self.root.name+'-outside-evidence.txt');outside.write_text('foreign evidence')
        self.addCleanup(lambda:outside.unlink(missing_ok=True))
        for field,value in [('group_key','f'*64),('generation',2),('evidence','relative')]:
            bad=copy.deepcopy(args);setattr(bad,field,value)
            with self.assertRaises(ValueError):placement.reconcile_container(self.root,bad)
        bad=copy.deepcopy(args);bad.evidence=str(outside)
        with self.assertRaises(ValueError):placement.reconcile_container(self.root,bad)
        saved=placement.read_registry(self.root)
        for field,value in [('creator_owner','foreign'),('target',dict(group['target'],session='other')),('state','ready')]:
            bad=copy.deepcopy(saved);bad['groups'][group['key']][field]=value;placement.save_registry(self.root,bad)
            with self.assertRaises(ValueError):placement.reconcile_container(self.root,args)
        placement.save_registry(self.root,saved)
        good=placement.reconcile_container(self.root,args);self.assertTrue(good['reconciled'])
        group=placement.read_registry(self.root)['groups'][group['key']]
        placement.validate_reconciliation(self.root,group,backend)
        evidence.write_text('changed')
        with self.assertRaises(ValueError):placement.validate_reconciliation(self.root,group,backend)
        self.assertEqual(self.creates(world),before)

    def test_displaced_native_identity_each_field_and_complete_hc_inventory(self):
        import placement
        for route in ['herdr1','hc']:
            world,task,worker=self.fresh_worker('displaced-native-'+route,route)
            record=tasks.read_task(self.root,task);record['envelope_receipt']={'path':'received'};tasks.save_task(self.root,record)
            member=record['attempts'][-1]['placement'];group=placement.read_registry(self.root)['groups'][member['group_key']]
            backend=self.authorization(task,route)['backend'];worker['agent_status']='idle'
            if route=='hc':worker['status']={'state':'idle'}
            inventory=backend.inventory()
            self.assertTrue(placement.displaced_inventory(self.root,group,backend,inventory))
            bad=copy.deepcopy(inventory);bad['spaces'][member['workspace_id']]['panes'].append(dict(terminal_id='foreign',pane_id='foreign'))
            with self.assertRaises(ValueError):placement.displaced_inventory(self.root,group,backend,bad)
            if route=='herdr1':
                original=world.native
                for field,value in [('terminal_id','foreign'),('agent','claude'),('name','foreign'),('agent_status','working')]:
                    def native(argv,**kw):
                        result=original(argv,**kw)
                        if argv[3:5]==['agent','get'] and argv[-1]==member['pane']:
                            result['result']['agent'][field]=value
                        return result
                    with patch.object(placement,'native',native):
                        with self.assertRaises(ValueError):placement.displaced_inventory(self.root,group,backend,inventory)
            else:
                bad=copy.deepcopy(inventory);bad['terminals']['t999']=world.terminal('t999',{'herdr.space':member['workspace_id']})
                with self.assertRaises(ValueError):placement.displaced_inventory(self.root,group,backend,bad)
                for field,value in [('address','t999'),('created_ms',999),('name','foreign'),('status',dict(state='working'))]:
                    bad=copy.deepcopy(inventory);bad['terminals'][member['pane']][field]=value
                    with self.assertRaises(ValueError):placement.displaced_inventory(self.root,group,backend,bad)
                original=world.native
                for change in [dict(hidden_finished=1),dict(machines=[dict(state='disconnected')])]:
                    def native(argv,**kw):
                        result=original(argv,**kw)
                        if argv[1:3]==['ls','--all']:result.update(change)
                        return result
                    with patch.object(placement,'native',native):
                        with self.assertRaises(ValueError):backend.inventory()

    def test_registry_read_does_not_create_state(self):
        import placement
        missing = self.root / 'missing'
        self.assertEqual(placement.read_registry(missing), {'version': 1, 'groups': {}})
        self.assertFalse(missing.exists())

    def test_canonical_target_is_full_and_route_normalized(self):
        import placement
        target = dict(route='herdr', session='fixture', socket_or_core='/fixture/socket',
                      machine_id=None)
        key = placement.group_key(self.owner, target)
        self.assertEqual(len(key), 64)
        target['route'] = 'herdr1'
        self.assertEqual(key, placement.group_key(self.owner, target))
        for field, value in [('session', 'other'), ('socket_or_core', '/other/socket'),
                             ('machine_id', 'saved-machine')]:
            other = dict(target, **{field: value})
            self.assertNotEqual(key, placement.group_key(self.owner, other))
        self.assertNotEqual(key, placement.group_key('/fixture/socket#w1:p2', target))

    def test_registry_refuses_symlink_fifo_and_oversize(self):
        import placement
        registry = self.root / 'worker-spaces.json'
        other = self.root / 'other'
        other.write_text('{"version":1,"groups":{}}')
        registry.symlink_to(other)
        with self.assertRaises(ValueError):
            placement.read_registry(self.root)
        registry.unlink()
        os.mkfifo(registry)
        with self.assertRaises(ValueError):
            placement.read_registry(self.root)
        registry.unlink()
        registry.write_bytes(b' ' * (2*1024*1024+1))
        with self.assertRaises(ValueError):
            placement.read_registry(self.root)


    def settled_fixture(self, member):
        task=tasks.read_task(self.root,member['task_id']);task['state']='cancelled';tasks.save_task(self.root,task)
        tasks.run(tasks.parser().parse_args(['settle',task['id'],'--owner',self.owner,
            '--session-id','ff08475d-0627-4047-89fd-86a87f58e8dc','--note','fixture retired',
            '--evidence','fixture confirms no background work']),self.root)

    def test_zero_effect_group_failure_allows_subsequent_open(self):
        import placement
        for route in ['herdr1','hc']:
            patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir(mode=0o700)
            world=self.world(route);first=self.task(route);original=world.native
            def failed(argv,**kwargs):
                if (argv[0]=='herdr' and argv[3:5]==['workspace','create']) or (argv[0]=='hc' and argv[1]=='run'):
                    world.calls.append(copy.deepcopy(argv));world.terminals['t1']['status_ms']=999;raise placement.NativeRejected('native command failed: server refused')
                return original(argv,**kwargs)
            with patch.object(placement,'native',failed):
                with self.assertRaises(ValueError):self.open(first,route)
            self.assertEqual(len(world.spaces),1);self.assertEqual(len(world.terminals),1)
            try:second=self.open(self.task(route),route)
            except ValueError as error:self.fail('zero-effect create failure poisoned target: '+str(error))
            self.assertIn('placement',second)
            self.assertTrue(self.open(second['placement']['task_id'],route)['already_open'])
            self.assertTrue(list((self.root/'worker-spaces').glob('**/rejected-*.json')))

    def test_rejected_intent_recovery_ignores_unrelated_session_changes(self):
        import placement
        for route in ['herdr1','hc']:
            with self.subTest(route=route):
                patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir(mode=0o700)
                world=self.world(route);first=self.task(route);original=world.native
                pending=False
                def refused(argv,**kwargs):
                    nonlocal pending
                    if (argv[0]=='herdr' and argv[3:5]==['workspace','create']) or (argv[0]=='hc' and argv[1]=='run'):
                        world.calls.append(copy.deepcopy(argv));pending=True
                        raise placement.NativeRejected('server refused creation')
                    if pending:
                        pending=False
                        raise OSError('inventory transport failed after refusal')
                    return original(argv,**kwargs)
                with patch.object(placement,'native',refused):
                    with self.assertRaises(placement.NativeRejected):self.open(first,route)
                group=next(iter(placement.read_registry(self.root)['groups'].values()))
                self.assertTrue(group['creation_rejected'])
                self.assertEqual(group['state'],'ambiguous')
                if route=='herdr1':
                    original(['herdr','--session','fixture','workspace','create','--cwd','/owner',
                              '--label','unrelated-owner-tab','--no-focus'])
                else:
                    world.terminals['t999']=world.terminal('t999',{},name='unrelated-owner-tab')
                    world.doc['spaces'][0]['tabs'].append(dict(id='unrelated-tab',name='Owner',
                        root=dict(id='unrelated-pane',type='block',content=dict(terminal='t999'))))
                try:result=self.open(self.task(route),route)
                except ValueError as error:self.fail('unrelated changes poisoned rejected intent: '+str(error))
                self.assertIn('placement',result)
                self.assertTrue(list((self.root/'worker-spaces').glob('**/rejected-*.json')))

    def test_legacy_rejected_intent_keeps_full_inventory_proof(self):
        import placement
        for route in ['herdr1','hc']:
            with self.subTest(route=route):
                patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir(mode=0o700)
                world=self.world(route);original=world.native
                backend=(placement.Herdr if route=='herdr1' else placement.Hc)(self.owner,'fixture',None,world.proof)
                before=placement.inventory_fingerprint(backend.inventory())
                def refused(argv,**kwargs):
                    if (argv[0]=='herdr' and argv[3:5]==['workspace','create']) or (argv[0]=='hc' and argv[1]=='run'):
                        raise placement.NativeRejected('server refused creation')
                    return original(argv,**kwargs)
                with patch.object(placement,'native',refused), patch.object(placement,'discard_empty_intent',side_effect=OSError('inventory unavailable')):
                    with self.assertRaises(placement.NativeRejected):self.open(self.task(route),route)
                registry=placement.read_registry(self.root);group=next(iter(registry['groups'].values()))
                group.pop('pre_create_inventory_scope');group['pre_create_inventory_sha256']=before
                placement.save_registry(self.root,registry)
                self.assertIn('placement',self.open(self.task(route),route))

    def test_rejected_intent_keeps_partial_native_objects_on_both_routes(self):
        import placement
        for route in ['herdr1','hc']:
            with self.subTest(route=route):
                patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir(mode=0o700)
                world=self.world(route);original=world.native;first=self.task(route)
                def partial(argv,**kwargs):
                    result=original(argv,**kwargs)
                    if (argv[0]=='herdr' and argv[3:5]==['workspace','create']) or (argv[0]=='hc' and argv[1]=='run'):
                        raise placement.NativeRejected('server failed after partial creation')
                    return result
                with patch.object(placement,'native',partial):
                    for _ in range(2):
                        with self.assertRaises(ValueError):self.open(first,route)
                        registry=placement.read_registry(self.root)
                        self.assertEqual(len(registry['groups']),1)
                        self.assertEqual(next(iter(registry['groups'].values()))['state'],'ambiguous')
                self.assertEqual(len(self.creates(world)),1)

    def test_preview_refuses_moved_or_unsettled_members(self):
        import placement
        for route in ['herdr1','hc']:
            patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir(mode=0o700)
            world=self.world(route);member=self.open(self.task(route),route)['placement'];wid=member['workspace_id']
            if route=='herdr1':
                worker=next(p for p in world.panes if p['terminal_id']==member['terminal_id'])
                world.tabs[wid]=[t for t in world.tabs[wid] if t['tab_id']!=member['tab_id']]
                worker.update(workspace_id='w1',tab_id='w1:t1',pane_id='w1:p77',agent='codex',agent_status='working')
            else:
                world.doc['spaces'][1]['tabs']=world.doc['spaces'][1]['tabs'][:1]
                world.doc['spaces'][0]['tabs'].append(dict(id='moved',root=dict(id='moved',content=dict(terminal=member['pane']))))
                world.terminals[member['pane']]['labels']={'herdr.space':'owner','herdr.tab':'moved'}
            self.assertEqual(self.preview(route)['candidates'],[])
            self.settled_fixture(member)
            self.assertEqual(self.preview(route)['candidates'],[])
            if route=='herdr1':world.panes.remove(worker)
            else:
                del world.terminals[member['pane']];world.doc['spaces'][0]['tabs'].pop()
            task=tasks.read_task(self.root,member['task_id']);task.pop('worker_settled',None);task['history']=[];tasks.save_task(self.root,task)
            self.assertEqual(self.preview(route)['candidates'],[])
            self.settled_fixture(member)
            self.assertEqual(len(self.preview(route)['candidates']),1)

    def test_symlinked_cos_state_dir_remains_compatible(self):
        real=self.root/'real';real.mkdir(mode=0o700);alias=self.root/'alias';alias.symlink_to(real,target_is_directory=True)
        env=dict(os.environ,COS_STATE_DIR=str(alias),PYTHONDONTWRITEBYTECODE='1')
        argv=[sys.executable,str(Path(tasks.__file__)),'new','--owner','fixture#controller','--topic','symlink',
              '--cwd',str(self.root),'--scope','fixture','--acceptance','fixture','--linear-waiver','fixture', *legacy_new_args(real, 'fixture#controller')]
        result=subprocess.run(argv,env=env,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        task=json.loads(result.stdout)['task']['id']
        self.assertTrue((real/task/'task.json').is_file())
        with patch.dict(os.environ,env):self.assertEqual(tasks.root_dir(),real.resolve())


    def test_binding_checks_actual_receipt_and_rebind_is_refused(self):
        import placement
        world=self.world();task=self.task();member=self.open(task)['placement']
        argv=['bind',task,'--owner',self.owner,'--pane',member['pane'],'--terminal-id',member['terminal_id']]
        tasks.run(tasks.parser().parse_args(argv),self.root)
        with self.assertRaises(ValueError):tasks.run(tasks.parser().parse_args([*argv,'--rebind','--evidence','fixture']),self.root)
        helper=self.helper_call(task,credentials=False)['helper'];record=tasks.read_task(self.root,task)
        h=helper['placement']
        placement.validate_binding(self.root,record,helper,h['pane'],h['terminal_id'],kind='shell')
        Path(h['creation_receipt']).write_text('{"tampered":true}')
        with self.assertRaises(ValueError):placement.validate_binding(self.root,record,helper,h['pane'],h['terminal_id'],kind='shell')

    def test_native_lost_response_never_retries_run(self):
        world=self.world('hc');task=self.task('hc');world.fail_after='run'
        for _ in range(2):
            with self.assertRaises(ValueError):self.open(task,'hc')
        self.assertEqual(sum(c[:2]==['hc','run'] for c in world.calls),1)
        self.assertEqual(len(world.terminals),2)

    def test_handoff_never_rewrites_panes_or_uses_focus(self):
        import placement
        world=self.world();task=self.task();self.open(task);record=tasks.read_task(self.root,task)
        before=placement.read_registry(self.root);successor='/fixture/socket#w1:p9'
        calls=copy.deepcopy(world.calls)
        placement.transfer_supervision(self.root,record,successor)
        after=placement.read_registry(self.root)
        for key,g in after['groups'].items():
            self.assertEqual(g['supervisor_owner'],successor)
            for old,new in zip(before['groups'][key]['members'],g['members']):
                self.assertEqual({k:v for k,v in new.items() if k!='supervisor_owner'},old)
        self.assertEqual(world.calls,calls)
        self.assertEqual(tasks.read_task(self.root,task),record)

    def test_preview_hidden_hc_and_foreground_are_refused(self):
        import placement
        for route in ['herdr1','hc']:
            patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir(mode=0o700)
            world=self.world(route);member=self.open(self.task(route),route)['placement'];self.settled_fixture(member)
            wid=member['workspace_id']
            if route=='herdr1':
                world.panes=[p for p in world.panes if p['pane_id']!=member['pane']]
                world.tabs[wid]=world.tabs[wid][:1]
            else:
                del world.terminals[member['pane']];world.doc['spaces'][1]['tabs']=world.doc['spaces'][1]['tabs'][:1]
                world.terminals['t999']=world.terminal('t999',{'herdr.space':wid,'herdr.tab':'hidden'})
                self.assertEqual(self.preview(route)['candidates'],[])
                del world.terminals['t999']
            self.assertEqual(len(self.preview(route)['candidates']),1)
            if route=='herdr1':
                native=world.native
                for pid,program in [(2,'/bin/zsh'),(1,'/usr/bin/vim')]:
                    def changed(argv,**kwargs):
                        result=native(argv,**kwargs)
                        if argv[3:5]==['pane','process-info']:
                            result['result']['process_info']['foreground_processes']=[dict(pid=pid,argv=[program])]
                        return result
                    with patch.object(placement,'native',changed):self.assertEqual(self.preview(route)['candidates'],[])
            else:
                anchor=world.terminals[world.doc['spaces'][1]['tabs'][0]['root']['children'][0]['content']['terminal']]
                original=copy.deepcopy(anchor['foreground'])
                for foreground in [dict(pid=anchor['pid']+1,program='zsh'),dict(pid=anchor['pid'],program='vim')]:
                    anchor['foreground']=foreground;self.assertEqual(self.preview(route)['candidates'],[])
                anchor['foreground']=original
            self.assertEqual(len(self.preview(route)['candidates']),1)


    def test_empty_timeout_remains_ambiguous(self):
        import placement
        world=self.world('hc');task=self.task('hc');original=world.native
        def timeout(argv,**kwargs):
            if argv[:2]==['hc','run']:
                world.calls.append(copy.deepcopy(argv));raise TimeoutError('response may still arrive')
            return original(argv,**kwargs)
        with patch.object(placement,'native',timeout):
            for _ in range(2):
                with self.assertRaises((ValueError,TimeoutError)):self.open(task,'hc')
        self.assertEqual(sum(c[:2]==['hc','run'] for c in world.calls),1)

    def test_partial_rejected_create_never_retries(self):
        import placement
        world=self.world('hc');task=self.task('hc');original=world.native
        def rejected(argv,**kwargs):
            result=original(argv,**kwargs)
            if argv[:2]==['hc','run']:raise placement.NativeRejected('server failed after reserving a terminal')
            return result
        with patch.object(placement,'native',rejected):
            for _ in range(2):
                with self.assertRaises(ValueError):self.open(task,'hc')
                registry=placement.read_registry(self.root)
                self.assertEqual(len(registry['groups']),1)
                self.assertEqual(next(iter(registry['groups'].values()))['state'],'ambiguous')
        self.assertEqual(sum(c[:2]==['hc','run'] for c in world.calls),1)


    def test_pre_dispatch_refusal_does_not_poison_target(self):
        import placement
        world=self.world();task=self.task()
        def refused(backend):
            world.panes[0]['terminal_id']='replacement-controller'
            group=next(iter(placement.read_registry(self.root)['groups'].values()))
            world.spaces.append(dict(workspace_id='w999',label=group['name']))
            world.tabs['w999']=[dict(tab_id='w999:t1')]
            world.panes.append(dict(workspace_id='w999',tab_id='w999:t1',pane_id='w999:p1',terminal_id='foreign'))
            raise ValueError('caller changed before dispatch')
        with patch.object(placement.Herdr,'before_mutation',refused):
            with self.assertRaises(ValueError):self.open(task)
        self.assertEqual(self.creates(world),[])
        self.assertEqual(placement.read_registry(self.root)['groups'],{})
        world.spaces=[space for space in world.spaces if space['workspace_id']!='w999']
        del world.tabs['w999'];world.panes=[pane for pane in world.panes if pane['workspace_id']!='w999']
        try:result=self.open(self.task())
        except ValueError as error:self.fail('pre-dispatch refusal poisoned target: '+str(error))
        self.assertIn('placement',result)

    def test_native_rejection_requires_acknowledgement(self):
        import placement
        cases=[({'error':{'code':'workspace_create_failed'}},True),({'error':{'kind':'invalid_params'}},True),
               ({'error':{'code':'transport_timeout'}},False),({'error':None},False)]
        for value,acknowledged in cases:
            code='import sys;sys.stderr.write('+repr(json.dumps(value))+');sys.exit(1)'
            with self.assertRaises(ValueError) as caught:placement.native([sys.executable,'-c',code])
            self.assertEqual(isinstance(caught.exception,placement.NativeRejected),acknowledged)


    PLAIN_CREATE_FAILURE='echo "failed to connect to socket" >&2; exit 1'

    def unclassified_group_failure(self,route):
        """Fail the group create with plain-text stderr through the real classifier."""
        import placement
        world=self.world(route);first=self.task(route);original=world.native
        def failing(argv,**kwargs):
            if (argv[0]=='herdr' and argv[3:5]==['workspace','create']) or argv[:2]==['hc','run']:
                world.calls.append(copy.deepcopy(argv))
                return REAL_NATIVE(['sh','-c',self.PLAIN_CREATE_FAILURE])
            return original(argv,**kwargs)
        with patch.object(placement,'native',failing):
            with self.assertRaises(ValueError) as caught:self.open(first,route)
        self.assertNotIsInstance(caught.exception,placement.NativeRejected)
        group=next(iter(placement.read_registry(self.root)['groups'].values()))
        self.assertEqual(group['state'],'ambiguous')
        return world,group

    def settle_args(self,route,group,evidence,generation=None):
        return tasks.parser().parse_args(['group-settle','--owner',self.owner,
            '--hc-session' if route=='hc' else '--herdr-session','fixture','--group-key',group['key'],
            '--generation',str(generation or group['generation']),'--evidence',str(evidence)])

    def age_ambiguity(self,seconds=60):
        import placement
        registry=placement.read_registry(self.root)
        for group in registry['groups'].values():
            if group['state']=='ambiguous':group['ambiguous_at']-=seconds
        placement.save_registry(self.root,registry)

    def test_ambiguous_group_without_side_effect(self):
        """D2 residual: a plain-stderr create failure left the target ambiguous for good."""
        import placement
        for route in ['herdr1','hc']:
            with self.subTest(route=route):
                patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir()
                world,group=self.unclassified_group_failure(route)
                self.assertEqual(len(world.spaces),1);self.assertEqual(len(world.terminals),1)
                second=self.task(route);before=len(self.creates(world))
                with self.assertRaisesRegex(ValueError,'ambiguous native creation without a saved response'):
                    self.open(second,route)
                self.assertEqual(len(self.creates(world)),before)
                choices=tasks.parser()._subparsers._group_actions[0].choices
                self.assertTrue('group-settle' in choices,'no controller command settles an ambiguous group')
                evidence=self.root/second/'settle-evidence.txt'
                evidence.write_text('Controller listed the native session: no worker space or anchor terminal.')
                with self.assertRaisesRegex(ValueError,'late native creation'):
                    tasks.run(self.settle_args(route,group,evidence),self.root)
                self.age_ambiguity()
                result=tasks.run(self.settle_args(route,group,evidence),self.root)
                self.assertTrue(result['settled']);self.assertIsNone(result['restored_generation'])
                self.assertEqual(placement.read_registry(self.root)['groups'],{})
                audit=json.loads(Path(result['rejected']['path']).read_text())
                self.assertEqual(audit['state'],'rejected')
                self.assertEqual(audit['settlement']['evidence']['path'],str(evidence))
                self.assertEqual(len(self.creates(world)),before)
                try:opened=self.open(second,route)
                except ValueError as error:self.fail('settled target still refuses allocation: '+str(error))
                self.assertEqual(len(self.creates(world)),before+2)
                self.assertTrue(self.open(second,route)['already_open'])
                ready=next(iter(placement.read_registry(self.root)['groups'].values()))
                with self.assertRaisesRegex(ValueError,'exact ambiguous'):
                    tasks.run(self.settle_args(route,ready,evidence),self.root)
                self.assertEqual(opened['placement']['generation'],1)

    def test_ambiguous_group_settle_refuses_wrong_identity_and_evidence(self):
        import placement
        world,group=self.unclassified_group_failure('herdr1');self.age_ambiguity()
        task=self.task();evidence=self.root/task/'settle-evidence.txt';evidence.write_text('checked')
        outside=self.root.parent/(self.root.name+'-outside-settle.txt');outside.write_text('foreign')
        self.addCleanup(lambda:outside.unlink(missing_ok=True))
        for bad in [self.settle_args('herdr1',group,evidence,generation=2),
                    self.settle_args('herdr1',group,outside),self.settle_args('herdr1',group,'relative')]:
            with self.assertRaises(ValueError):tasks.run(bad,self.root)
        saved=placement.read_registry(self.root)
        for field,value in [('creator_owner','foreign'),('target',dict(group['target'],session='other'))]:
            changed=copy.deepcopy(saved);changed['groups'][group['key']][field]=value
            placement.save_registry(self.root,changed)
            with self.assertRaises(ValueError):tasks.run(self.settle_args('herdr1',group,evidence),self.root)
        placement.save_registry(self.root,saved)
        self.assertEqual(placement.read_registry(self.root),saved)
        self.assertFalse(list((self.root/'worker-spaces').glob('**/rejected-*.json')))
        self.assertTrue(tasks.run(self.settle_args('herdr1',group,evidence),self.root)['settled'])

    def test_ambiguous_group_settle_never_discards_created_group(self):
        import placement
        for route,kind in [('herdr1','workspace'),('hc','run')]:
            with self.subTest(route=route):
                patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir()
                # The native side creates the space/terminal, then the answer is lost.
                world=self.world(route);first=self.task(route);world.fail_after=kind
                with self.assertRaises(ValueError) as caught:self.open(first,route)
                self.assertNotIsInstance(caught.exception,placement.NativeRejected)
                world.fail_after=None
                group=next(iter(placement.read_registry(self.root)['groups'].values()))
                self.assertEqual(group['state'],'ambiguous');self.age_ambiguity()
                saved=placement.read_registry(self.root);created=len(self.creates(world))
                evidence=self.root/first/'settle-evidence.txt';evidence.write_text('checked')
                with self.assertRaisesRegex(ValueError,'never discard a created group'):
                    tasks.run(self.settle_args(route,group,evidence),self.root)
                self.assertEqual(placement.read_registry(self.root),saved)
                self.assertFalse(list((self.root/'worker-spaces').glob('**/rejected-*.json')))
                self.assertEqual(len(self.creates(world)),created)

    def test_ambiguous_group_settle_refuses_saved_creation_receipt(self):
        import placement
        for route in ['herdr1','hc']:
            with self.subTest(route=route):
                patch.stopall();self.root=Path(self.tmp.name)/route;self.root.mkdir()
                world,group=self.unclassified_group_failure(route);self.age_ambiguity()
                task=self.task(route);evidence=self.root/task/'settle-evidence.txt';evidence.write_text('checked')
                path=placement.creation_path(self.root,group['anchor'])
                placement.write_json(path,dict(result='saved response'),exclusive=True)
                saved=placement.read_registry(self.root)
                with self.assertRaisesRegex(ValueError,'creation receipt exists'):
                    tasks.run(self.settle_args(route,group,evidence),self.root)
                self.assertEqual(placement.read_registry(self.root),saved)
                self.assertTrue(path.exists())

    def test_herdr_inventory_rechecks_controller_socket(self):
        import placement
        world=self.world();backend=placement.Herdr(self.owner,'fixture',None,world.proof)
        backend.inventory();original=world.native
        def different(argv,**kwargs):
            if argv[3:]==['status','server']:return 'socket: /different\n'
            return original(argv,**kwargs)
        with patch.object(placement,'native',different):
            with self.assertRaises(ValueError):backend.inventory()
        self.assertEqual(self.creates(world),[])

    def terse_hc(self):
        world=self.world('hc');original=world.native
        def native(argv,**kwargs):
            value=original(argv,**kwargs)
            if argv[:2]==['hc','run']:
                return {key:value[key] for key in ('address','name','cwd','state')}
            return value
        import placement
        patch.object(placement,'native',native).start()
        return world,native

    def test_hc_terse_run_uses_durable_native_readback(self):
        import placement
        world,_=self.terse_hc();task=self.task('hc')
        try:opened=self.open(task,'hc')
        except (ValueError,KeyError,TypeError) as error:self.fail('terse native run failed: '+str(error))
        member=opened['placement'];raw=placement.check_receipt(member)
        self.assertNotIn('labels',raw)
        self.assertEqual(json.loads(Path(member['native_receipt']).read_text())['labels'],member['labels'])
        self.assertEqual(self.open(task,'hc')['placement'],member)
        self.assertEqual(sum(call[:2]==['hc','run'] for call in world.calls),2)

    def test_hc_lost_readback_keeps_run_receipt_and_never_repeats_run(self):
        import placement
        world,native=self.terse_hc();task=self.task('hc');lost=False
        def failing(argv,**kwargs):
            nonlocal lost
            if argv[:2]==['hc','get'] and argv[-1]!='t1' and not lost:
                lost=True
                paths=list((self.root/'worker-spaces').glob('*/g1/anchor.json'))
                self.assertEqual(len(paths),1)
                self.assertEqual(json.loads(paths[0].read_text())['address'],argv[-1])
                raise TimeoutError('native get response lost')
            return native(argv,**kwargs)
        with patch.object(placement,'native',failing):
            with self.assertRaises(TimeoutError):self.open(task,'hc')
        self.assertEqual(sum(call[:2]==['hc','run'] for call in world.calls),1)
        self.assertIn('placement',self.open(task,'hc'))
        self.assertEqual(sum(call[:2]==['hc','run'] for call in world.calls),2)

    def test_hc_run_and_native_receipts_are_independently_checked(self):
        import placement,hashlib
        world,_=self.terse_hc();member=self.open(self.task('hc'),'hc')['placement']
        backend=placement.Hc(self.owner,'fixture',None,world.proof)
        run_path=Path(member['creation_receipt']);original=run_path.read_bytes()
        for field,value in [('address','t999'),('name','other'),('cwd','/other'),('state','finished'),('pid',999)]:
            changed=json.loads(original);changed[field]=value;run_path.write_text(json.dumps(changed))
            altered=dict(member,creation_sha256=hashlib.sha256(run_path.read_bytes()).hexdigest())
            with self.assertRaises(ValueError,msg=field):placement.validate_record(self.root,backend,altered)
        run_path.write_bytes(original)
        with self.assertRaises(ValueError):placement.validate_record(self.root,backend,dict(member,native_receipt='/foreign.json'))
        native_path=Path(member['native_receipt']);native_path.write_bytes(native_path.read_bytes()+b' ')
        with self.assertRaises(ValueError):placement.validate_record(self.root,backend,member)

    def hc_placed_records(self):
        """The placed worker and its group's anchor, with an hc backend for both."""
        import placement
        world,_=self.terse_hc();backend=placement.Hc(self.owner,'fixture',None,world.proof)
        member=self.open(self.task('hc'),'hc')['placement']
        group=next(iter(placement.read_registry(self.root)['groups'].values()))
        return backend,(member,group['anchor'])

    def hc_readback(self,record,change):
        """Validate `record` against its native readback receipt edited by
        `change(item)`, then restore the receipt."""
        import placement,hashlib
        native_path=Path(record['native_receipt']);original=native_path.read_bytes()
        item=json.loads(original);change(item);native_path.write_text(json.dumps(item))
        try:
            return placement.validate_record(self.root,self.backend,
                dict(record,native_sha256=hashlib.sha256(native_path.read_bytes()).hexdigest()))
        finally:native_path.write_bytes(original)

    def test_hc_foreign_readback_label_is_ignored(self):
        # herdr-app 0.1.15 adds its own `where` label to every terminal it shows.
        self.backend,records=self.hc_placed_records()
        for record in records:
            try:self.hc_readback(record,lambda item:item['labels'].update({'where':'cos3.x / 1'}))
            except ValueError as error:self.fail(record['role']+': foreign where label refused: '+str(error))

    def test_hc_readback_owned_label_change_or_loss_fails(self):
        import placement
        self.backend,records=self.hc_placed_records()
        for record in records:
            # cos.* first: identities() re-reads herdr.space/tab after this check.
            for key in sorted(record['labels'],key=lambda key:not key.startswith('cos.')):
                for label,change in [('changed',lambda labels,key=key:labels.update({key:'other'})),
                                     ('missing',lambda labels,key=key:labels.pop(key))]:
                    with self.assertRaises(ValueError,msg=record['role']+' '+label+' '+key):
                        self.hc_readback(record,lambda item,change=change:(change(item['labels']),item['labels'].update({'where':'x'})))
            with self.assertRaises(ValueError,msg=record['role']+' unexpected owned key'):
                self.hc_readback(record,lambda item:item['labels'].update({'cos.extra':'x'}))
            with self.assertRaises(ValueError,msg=record['role']+' notify'):
                self.hc_readback(record,lambda item:item.update(notify=True))
            placement.validate_record(self.root,self.backend,record)

    def test_hc_capture_refuses_missing_creation_and_process_identity(self):
        import placement
        world,native=self.terse_hc();member=self.open(self.task('hc'),'hc')['placement']
        backend=placement.Hc(self.owner,'fixture',None,world.proof)
        response=placement.check_receipt(member);Path(member['native_receipt']).unlink()
        for field,value in [('created_ms',None),('pid',0)]:
            incoming={k:v for k,v in member.items() if k not in {'native_receipt','native_sha256'}}
            def incomplete(argv,**kwargs):
                result=native(argv,**kwargs)
                if argv[:2]==['hc','get'] and argv[-1]==member['pane']:result[field]=value
                return result
            with patch.object(placement,'native',incomplete):
                with self.assertRaises(ValueError,msg=field):backend.capture_identity(response,incoming)

    def test_hc_unknown_publication_is_never_retried(self):
        import placement
        world,native=self.terse_hc();task=self.task('hc');lost=False
        def failing(argv,**kwargs):
            nonlocal lost
            if argv[:2]==['hc','get'] and argv[-1]!='t1' and not lost:
                lost=True;raise TimeoutError('readback lost before publication')
            return native(argv,**kwargs)
        with patch.object(placement,'native',failing):
            with self.assertRaises(TimeoutError):self.open(task,'hc')
        registry=placement.read_registry(self.root)
        next(iter(registry['groups'].values()))['anchor']['publication_state']='started'
        placement.save_registry(self.root,registry)
        before=sum(c[:2]==['rpc','doc.set'] for c in world.calls)
        with self.assertRaises(ValueError):self.open(task,'hc')
        self.assertEqual(sum(c[:2]==['hc','run'] for c in world.calls),1)
        self.assertEqual(sum(c[:2]==['rpc','doc.set'] for c in world.calls),before)

    def test_hc_publication_checkpoint_precedes_native_write(self):
        import placement
        world,_=self.terse_hc();original=world.rpc;checked=0
        def rpc(method,params):
            nonlocal checked
            if method=='doc.set':
                checked+=1
                group=next(iter(placement.read_registry(self.root)['groups'].values()))
                latest=group['members'][-1] if group['members'] else group['anchor']
                self.assertEqual(latest.get('publication_state'),'started')
            return original(method,params)
        world.rpc=rpc
        self.open(self.task('hc'),'hc')
        self.assertEqual(checked,2)

    def test_hc_capture_refuses_nonlocal_or_missing_run_address(self):
        import placement
        world,native=self.terse_hc();member=self.open(self.task('hc'),'hc')['placement']
        backend=placement.Hc(self.owner,'fixture',None,world.proof)
        raw=placement.check_receipt(member);native_path=Path(member['native_receipt'])
        for address in [None,'machine/t1','--all']:
            native_path.unlink(missing_ok=True)
            incoming={k:v for k,v in member.items() if k not in {'native_receipt','native_sha256'}}
            def invalid(argv,**kwargs):
                if argv[:2]==['hc','get'] and argv[-1]==address:
                    return dict(world.terminals[member['pane']],address=address)
                return native(argv,**kwargs)
            with patch.object(placement,'native',invalid):
                with self.assertRaises(ValueError,msg=address):backend.capture_identity(dict(raw,address=address),incoming)

    def test_hc_known_publication_rechecks_controller_and_result(self):
        import placement
        for controller_present in [False,True]:
            patch.stopall();self.root=Path(self.tmp.name)/('publication-'+str(controller_present));self.root.mkdir(mode=0o700)
            world,_=self.terse_hc();member=self.open(self.task('hc'),'hc')['placement']
            registry=placement.read_registry(self.root);group=registry['groups'][member['group_key']]
            world.doc['spaces']=[s for s in world.doc['spaces'] if s['id']!=group['workspace_id']]
            group['anchor']['publication_state']='not-started'
            backend=placement.Hc(self.owner,'fixture',None,world.proof)
            if controller_present:world.terminals['t1']['labels']['herdr.space']=group['workspace_id']
            else:backend.publish=lambda *args:None
            inventory=backend.inventory()
            with self.assertRaises(ValueError,msg=controller_present):
                placement.reconcile_publication(self.root,registry,group,group['anchor'],backend,inventory)

    def test_hc_anchor_waits_for_native_foreground_readback(self):
        import placement
        world,native=self.terse_hc();reads=0
        def warming(argv,**kwargs):
            nonlocal reads
            item=native(argv,**kwargs)
            if argv[:2]==['hc','get'] and item.get('labels',{}).get('cos.role')=='anchor':
                reads+=1
                if reads<=2:item.pop('foreground',None)
            return item
        with patch.object(placement,'native',warming):self.open(self.task('hc'),'hc')
        anchor=next(iter(placement.read_registry(self.root)['groups'].values()))['anchor']
        facts=json.loads(Path(anchor['native_receipt']).read_text())
        self.assertEqual((facts.get('foreground') or {}).get('pid'),anchor['pid'])
        self.assertEqual(sum(c[:2]==['hc','run'] for c in world.calls),2)

    def test_hc_anchor_readback_deadline_is_bounded(self):
        import placement
        world,native=self.terse_hc();member=self.open(self.task('hc'),'hc')['placement']
        backend=placement.Hc(self.owner,'fixture',None,world.proof);raw=placement.check_receipt(member)
        Path(member['native_receipt']).unlink()
        incoming={k:v for k,v in member.items() if k not in {'native_receipt','native_sha256'}}
        incoming['role']='anchor'
        def missing(argv,**kwargs):
            item=native(argv,**kwargs)
            if argv[:2]==['hc','get'] and argv[-1]==member['pane']:item.pop('foreground',None)
            return item
        with patch.object(placement,'native',missing),patch.object(placement.time,'monotonic',side_effect=[0,3]),\
             patch.object(placement.time,'sleep',side_effect=lambda *_:self.fail('unbounded readback wait')):
            with self.assertRaises(ValueError):backend.capture_identity(raw,incoming)

    def test_hc_recovery_uses_publication_journal_over_stale_task(self):
        import placement
        class Crash(BaseException):pass
        world,_=self.terse_hc();task=self.task('hc');original=placement.Hc.publish
        def crash(backend,group,member):
            if member['role']=='worker':raise Crash('exit after publication checkpoint')
            return original(backend,group,member)
        with patch.object(placement.Hc,'publish',crash):
            with self.assertRaises(Crash):self.open(task,'hc')
        record=tasks.read_task(self.root,task)['attempts'][-1]['placement']
        self.assertEqual(record['publication_state'],'not-started')
        group=next(iter(placement.read_registry(self.root)['groups'].values()))
        self.assertEqual(group['members'][0]['publication_state'],'started')
        sets=sum(c[:2]==['rpc','doc.set'] for c in world.calls)
        with self.assertRaises(ValueError):self.open(task,'hc')
        self.assertEqual(sum(c[:2]==['rpc','doc.set'] for c in world.calls),sets)
        self.assertEqual(sum(c[:2]==['hc','run'] for c in world.calls),2)

    def test_hc_publication_journal_requires_unique_member(self):
        import placement
        member=dict(allocation_id='allocation',publication_state='not-started')
        with self.assertRaises(ValueError):placement.recorded_publication_state(dict(members=[member,dict(member)]),member)


    # hc refusals of 2026-12-08: a terminal without a layout leaf, and a start that worker-open lost.

    def must_run(self, *argv):
        try:
            return tasks.run(tasks.parser().parse_args([str(item) for item in argv]), self.root)
        except (ValueError, OSError, KeyError, TypeError) as error:
            self.fail(argv[0] + ' was refused: ' + str(error))

    def refused(self, message, *argv):
        with self.assertRaisesRegex(ValueError, message):
            tasks.run(tasks.parser().parse_args([str(item) for item in argv]), self.root)

    def hc_claude_launch(self, kind='claude'):
        """A reserved auto-v1 attempt on hc; each worker `hc run` spawns one inert process."""
        import placement
        world = self.world('hc')
        if kind == 'codex':
            task, executable = self.auto_codex_task(route='hc')
            prompt = self.fixture_prompts[task]
        else:
            task, executable, prompt = self.auto_claude_task(route='hc'), NATIVE, 'fixture prompt'
        launch = self.must_run('launch-command', task, '--owner', self.owner, '--prompt', prompt)
        path = self.root / task / 'launch.json'
        path.write_text(json.dumps(launch))
        state = {'processes': [], 'argv': list(launch['argv']), 'lose_reply': False}
        original = world.native
        def native(argv, **kwargs):
            result = original(argv, **kwargs)
            if argv[:2] == ['hc', 'run'] and '--' in argv:
                time.sleep(.03)
                child = self.inert_process(executable)
                state['processes'].append(child)
                world.terminals[result['address']].update(created_ms=int(time.time() * 1000), pid=child.pid,
                    foreground={'pid': child.pid, 'argv': list(launch['argv'])})
                if state['lose_reply']:
                    raise TimeoutError('native response lost after creation')
            return result
        patch.object(placement, 'native', native).start()
        return world, task, ['worker-open', task, '--owner', self.owner, '--hc-session', 'fixture',
                             '--launch-file', str(path)], state

    def inert_process(self, executable=NATIVE):
        """Start a copy of `sleep` or of owned_codex_copy; either does nothing until the test ends."""
        codex = Path(executable).name == 'codex'
        child = subprocess.Popen([str(executable), *(['-c', 'read -r -t 60 _'] if codex else ['60'])],
                                 stdin=subprocess.PIPE if codex else subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        if codex:   # `read` waits as long as this end of its input stays open
            self.addCleanup(child.stdin.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        return child

    def copied_native(self, folder):
        # Keep the `native-sleep` basename: Ubuntu 26.04 ships uutils multicall sleep.
        copied = Path(self.tmp.name) / folder / 'native-sleep'
        copied.parent.mkdir(mode=0o700)
        shutil.copy2(NATIVE, copied)
        return copied

    def hc_lost_publication(self):
        """worker-open whose process starts but whose layout write is never applied or answered."""
        world, task, argv, state = self.hc_claude_launch()
        original = world.rpc
        def rpc(method, params):
            if method == 'doc.set' and state['processes']:
                state['lost'] = copy.deepcopy(params['value'])
                raise TimeoutError('layout write lost')
            return original(method, params)
        with patch.object(world, 'rpc', rpc):
            self.refused('publication timeout', *argv)
        world.terminals[tasks.read_task(self.root, task)['attempts'][-1]['pane']]['status'] = {'state': 'done'}
        return world, task, argv, state

    def native_mutations(self, world):
        return [call for call in world.calls if call[:2] in (['hc', 'run'], ['rpc', 'doc.set'])
                or call[:2] in (['hc', 'kill'], ['hc', 'rm'], ['hc', 'send'])]

    def drop_leaf(self, world, pane):
        import placement
        for space in world.doc['spaces']:
            space['tabs'] = [tab for tab in space['tabs']
                             if pane not in [address for _, address in placement.leaves(tab['root'])]]

    def place_leaf(self, world, space, tab, pane):
        world.doc['spaces'][space]['tabs'].append(dict(id=tab, name='placed', root=dict(id=tab, type='row',
            children=[dict(id='leaf-' + pane, type='block', content=dict(terminal=pane))])))

    def test_timed_out_publication_is_recovered_without_a_second_write_or_process(self):
        import placement
        world, task, argv, state = self.hc_lost_publication()
        lost = tasks.read_task(self.root, task)
        self.assertEqual((lost['attempts'][-1]['native_start']['state'],
                          lost['attempts'][-1]['placement']['publication_state']), ('unknown', 'started'))
        self.assertNotIn('quota_selection', lost)
        running = ['update', task, '--owner', self.owner, '--state', 'running', '--note', 'x', '--evidence', 'x']
        self.refused('hc native start is not verified', *running)
        self.renew_selection(task)
        self.refused('not bound to this attempt', *argv)
        before = self.native_mutations(world)
        recovered = self.must_run('recover-start', task, '--owner', self.owner)
        recovery, attempt = recovered['recovery'], recovered['task']['attempts'][-1]
        self.assertEqual((recovery['outcome'], recovery['layout'], recovery['reservation_restored']),
                         ('started', 'absent', True))
        self.assertEqual(recovery['process']['pid'], state['processes'][0].pid)
        self.assertEqual((attempt['native_started'], attempt['native_start']['state'], attempt['placement']['state']),
                         (True, 'started', 'ready'))
        self.assertNotIn('start_unknown', attempt)
        self.assertEqual([entry['kind'] for entry in tasks.read_lineage_index(self.root, lost['origin'])['entries']][-3:],
                         ['start_intent', 'ambiguous_start', 'start'])
        self.assertEqual(self.must_run(*running)['task']['state'], 'running')
        self.refused('without a start receipt', 'recover-start', task, '--owner', self.owner)
        try:
            tasks.run(tasks.parser().parse_args(argv), self.root)
        except ValueError:
            pass
        self.assertEqual(self.native_mutations(world), before)
        self.assertEqual(len(state['processes']), 1)
        # The recovered attempt ends and settles like any other.
        world.terminals[attempt['pane']]['state'] = 'finished'
        state['processes'][0].terminate()
        state['processes'][0].wait()
        self.must_run('update', task, '--owner', self.owner, '--state', 'needs-user', '--note', 'ended')
        settled = self.must_run('settle', task, '--owner', self.owner, '--session-id', str(uuid.uuid4()),
                                '--note', 'ended', '--evidence', 'x')['task']
        self.assertTrue(placement.verify_lineage_settled(self.root, settled))

    def test_timed_out_publication_is_recovered_only_in_its_own_place(self):
        world, task, _argv, state = self.hc_lost_publication()
        pane, empty = tasks.read_task(self.root, task)['attempts'][-1]['pane'], copy.deepcopy(world.doc)
        before = self.native_mutations(world)
        self.place_leaf(world, 0, 'elsewhere', pane)
        with self.assertRaises(ValueError):
            tasks.run(tasks.parser().parse_args(['recover-start', task, '--owner', self.owner]), self.root)
        self.assertNotIn('native_started', tasks.read_task(self.root, task)['attempts'][-1])
        world.doc = empty
        twin = self.inert_process()
        time.sleep(.03)
        world.terminals[pane]['foreground']['pid'] = twin.pid
        self.refused('another process than the one proven', 'recover-start', task, '--owner', self.owner)
        world.terminals[pane]['foreground']['pid'] = state['processes'][0].pid
        # The write that timed out was applied after all.
        world.doc = state['lost']
        self.assert_recovery_keeps_a_foreign_rewrite(task)
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['layout']), ('started', 'placed'))
        self.assertEqual(self.native_mutations(world), before)

    def test_tabless_recovery_interrupted_after_its_receipt_is_never_repeated(self):
        _world, task, _argv, _state = self.hc_lost_publication()
        recover = ['recover-start', task, '--owner', self.owner]
        append = tasks.append_lineage_index
        def interrupted(root, origin, item, **kwargs):
            if item.get('kind') == 'start':
                raise OSError('fixture interruption')
            return append(root, origin, item, **kwargs)
        with patch.object(tasks, 'append_lineage_index', interrupted), self.assertRaisesRegex(OSError, 'interruption'):
            tasks.run(tasks.parser().parse_args(recover), self.root)
        receipt, = (self.root / task).glob('placement-1/*.start.json')
        raw, before = receipt.read_bytes(), (self.root / task / 'task.json').read_bytes()
        with self.assertRaises((ValueError, OSError)):
            tasks.run(tasks.parser().parse_args(recover), self.root)
        self.assertEqual((receipt.read_bytes(), (self.root / task / 'task.json').read_bytes()), (raw, before))

    def test_an_attempt_is_reserved_and_its_launch_prepared_on_the_sqlite_ledger(self):
        """new, quota, attempt and launch-command find the task's files and its lineage chain on that ledger."""
        from item_store import SqliteItemStore
        client, database = Path(self.tmp.name) / 'sqlite-client.json', Path(self.tmp.name) / 'sqlite/ledger.sqlite3'
        SqliteItemStore(database).close()
        client.write_text(json.dumps({'schema': 1, 'boundary': 'work', 'backend': 'sqlite', 'path': str(database),
                                      'ledger_root': str(self.root)}))
        with patch.dict(os.environ, {'COS_LEDGER_CONFIG': str(client)}):
            _world, task, _argv, _state = self.hc_claude_launch()
            saved = tasks.read_task(self.root, task)
            chain = tasks.read_lineage_index(self.root, saved['origin'])
        self.assertFalse((self.root / task / 'task.json').exists())   # the record is in the database only
        self.assertEqual([entry['kind'] for entry in chain['entries']], ['member', 'reserve'])
        self.assertEqual(saved['lineage']['index_head'], chain['heads'][-1])
        self.assertTrue(Path(saved['quota_selection']['source']['path']).is_relative_to(self.root / task))

    def test_worker_open_killed_after_the_process_proof_is_recovered(self):
        class Killed(BaseException):
            pass
        world, task, argv, state = self.hc_claude_launch()
        original = tasks.advance_selection
        def advance(*args, **kwargs):
            if state['processes']:
                raise Killed()
            return original(*args, **kwargs)
        with patch.object(tasks, 'advance_selection', advance), self.assertRaises(Killed):
            tasks.run(tasks.parser().parse_args(argv), self.root)
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertEqual(attempt['native_start']['state'], 'intent')
        world.terminals[attempt['pane']]['status'] = {'state': 'done'}
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], len(state['processes'])), ('started', 1))

    def killed_start(self, route, save=None):
        """A worker start whose command dies right after its native create: (world, task, argv to start it, worker PID).

        With `save`, it dies just before the ledger save of that number after the native create. worker-open saves
        the task and then the registry, first with the creation receipt and then with the process proof.

        The command runs in a child process that ends with `os._exit`, which skips every except and finally
        block as a SIGKILL does. Only what outlives a killed command is left: the ledger files, the native
        server's state (carried back here, because the fixture keeps it in memory) and the worker process.
        """
        import placement
        if route == 'hc':
            world, task, argv, state = self.hc_claude_launch()
        else:
            world, task, _launch, _path, state = self.agy_bound()
            argv = ['worker-start', task, '--owner', self.owner]
        def worker():
            return state['process'] if route == 'herdr1' else next(iter(state['processes']), None)
        carried, original = Path(self.tmp.name) / ('native-state-' + task), placement.native
        def die():
            carried.write_bytes(pickle.dumps((worker().pid, {name: value for name, value in vars(world).items()
                                                             if isinstance(value, (list, dict, tuple, int, str))})))
            os._exit(0)
        def create_then_die(command, **kwargs):
            result = original(command, **kwargs)
            if worker() is not None and save is None:
                die()
            return result
        saves = []
        def counted(write):
            def saved(*args, **kwargs):
                if worker() is not None:
                    saves.append(write)
                    if len(saves) == save:
                        die()
                return write(*args, **kwargs)
            return saved
        child = os.fork()
        if child == 0:
            try:
                with patch.object(placement, 'native', create_then_die), \
                        patch.object(tasks, 'save_task', counted(tasks.save_task)), \
                        patch.object(placement, 'save_registry', counted(placement.save_registry)):
                    tasks.run(tasks.parser().parse_args(argv), self.root)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 0, 'the start never created its worker')
        pid, receiver = pickle.loads(carried.read_bytes())
        self.addCleanup(os.kill, pid, signal.SIGTERM)
        vars(world).update(receiver)
        if route == 'hc':
            state['processes'].append(SimpleNamespace(pid=pid))
            next(item for item in world.terminals.values() if item['pid'] == pid)['status'] = {'state': 'working'}
        else:
            state['process'] = SimpleNamespace(pid=pid)
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        created = 'ready' if route == 'herdr1' else 'started' if (save or 0) > 1 else 'creating'
        self.assertEqual((attempt['native_start']['state'], attempt['placement']['state'], attempt.get('start_unknown')),
                         ('intent', created, None))
        return world, task, argv, pid

    def interrupted_start(self, route):
        """The same stop, but the process that runs the start (this one) stays alive."""
        import placement
        class Interrupted(BaseException):
            pass
        if route == 'hc':
            world, task, argv, state = self.hc_claude_launch()
        else:
            world, task, _launch, _path, state = self.agy_bound()
            argv = ['worker-start', task, '--owner', self.owner]
        original = placement.native
        def native(command, **kwargs):
            result = original(command, **kwargs)
            if state.get('process') or state.get('processes'):
                raise Interrupted()
            return result
        with patch.object(placement, 'native', native), self.assertRaises(Interrupted):
            tasks.run(tasks.parser().parse_args(argv), self.root)
        return world, task, argv

    def after_the_start(self, seconds):
        """Let `seconds` pass on the clock that reconcile-start compares with the start intent."""
        import placement
        now = time.time
        return patch.object(placement.time, 'time', lambda: now() + seconds)

    def worker_creates(self, world):
        return len([call for call in world.calls if (call[:2] == ['hc', 'run'] and '--' in call)
                    or (call[0] == 'herdr' and call[3:5] == ['agent', 'start'])])

    def assert_start_not_promoted(self, world, task, argv, pattern):
        """reconcile-start refuses with `pattern` and changes nothing, and no second worker can be started."""
        def saved():
            origin = tasks.read_task(self.root, task)['origin']
            return ((self.root / task / 'task.json').read_bytes(), self.start_files(task),
                    tasks.lineage_index_path(self.root, origin).read_bytes())
        before, creates = saved(), self.worker_creates(world)
        self.assert_refused(pattern, lambda: tasks.run(
            tasks.parser().parse_args(['reconcile-start', task, '--owner', self.owner]), self.root))
        self.assertEqual(saved(), before)
        self.assert_no_second_worker(world, argv, creates)

    def assert_no_second_worker(self, world, argv, creates):
        with self.assertRaises(ValueError):
            tasks.run(tasks.parser().parse_args(argv), self.root)
        self.assertEqual(self.worker_creates(world), creates)

    def test_start_killed_right_after_native_creation_is_reconciled_and_recovered(self):
        for route, matched in (('hc', 'matched_process_but_missing_hc_run_receipt'),
                               ('herdr1', 'matched_process_without_start_receipt')):
            with self.subTest(route=route):
                world, task, argv, pid = self.killed_start(route)
                creates = self.worker_creates(world)
                with self.after_the_start(61):
                    result = self.must_run('reconcile-start', task, '--owner', self.owner)
                    self.assertEqual(result['reconciliation']['reason'], matched)
                    # A second look at the same start journals nothing again.
                    self.must_run('reconcile-start', task, '--owner', self.owner)
                saved = tasks.read_task(self.root, task)
                attempt = saved['attempts'][-1]
                self.assertEqual((saved['state'], attempt['start_unknown'], attempt['native_start']['state']),
                                 ('needs-user', True, 'unknown'))
                self.assertNotIn('quota_selection', saved)
                kinds = [entry['kind'] for entry in tasks.read_lineage_index(self.root, saved['origin'])['entries']]
                self.assertEqual(kinds[-2:], ['start_intent', 'ambiguous_start'])
                self.assert_no_second_worker(world, argv, creates)
                self.renew_selection(task)
                result = self.must_run('recover-start', task, '--owner', self.owner)
                self.assertEqual((result['recovery']['outcome'], result['recovery']['process']['pid']), ('started', pid))
                self.assertIs(result['task']['attempts'][-1]['native_started'], True)
                self.assertNotIn('start_unknown', result['task']['attempts'][-1])
                self.assertEqual(self.worker_creates(world), creates)

    def test_start_inside_its_lease_is_never_promoted(self):
        for route in ('hc', 'herdr1'):
            with self.subTest(route=route):
                world, task, argv, _pid = self.killed_start(route)
                # The process that ran the start is gone, so only the lease can refuse.
                self.assert_start_not_promoted(world, task, argv, 'still inside its lease')
                with self.after_the_start(50):
                    self.assert_start_not_promoted(world, task, argv, 'still inside its lease')

    def test_start_held_by_a_live_process_is_never_promoted(self):
        import placement
        for route in ('hc', 'herdr1'):
            with self.subTest(route=route):
                world, task, argv = self.interrupted_start(route)
                with self.after_the_start(3600):
                    self.assert_start_not_promoted(world, task, argv, 'still runs the native start')
                    with patch.object(placement.socket, 'gethostname', lambda: 'another-host'):
                        self.assert_start_not_promoted(world, task, argv, 'was run on host')

    def test_start_promotion_stopped_before_its_save_is_finished_by_the_next_run(self):
        for route in ('hc', 'herdr1'):
            with self.subTest(route=route), self.after_the_start(61):
                _world, task, _argv, pid = self.killed_start(route)
                with patch.object(tasks, 'save_task', side_effect=OSError('fixture stop')):
                    self.assert_refused('fixture stop', lambda: tasks.run(
                        tasks.parser().parse_args(['reconcile-start', task, '--owner', self.owner]), self.root))
                self.must_run('reconcile-start', task, '--owner', self.owner)
                recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
                self.assertEqual((recovery['outcome'], recovery['process']['pid']), ('started', pid))

    def test_start_without_a_recorded_holder_is_promoted_after_its_lease(self):
        world, task, argv, pid = self.killed_start('hc')
        saved = tasks.read_task(self.root, task)
        saved['attempts'][-1]['native_start'].pop('holder')
        tasks.save_task(self.root, saved)
        self.assert_start_not_promoted(world, task, argv, 'still inside its lease')
        with self.after_the_start(61):
            self.must_run('reconcile-start', task, '--owner', self.owner)
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['process']['pid']), ('started', pid))

    def registered_member(self, task):
        """(the attempt's own allocation, the registry's entry of it, the group)."""
        import placement
        member = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        group = placement.read_registry(self.root)['groups'][member['group_key']]
        entry, = [item for item in group['members'] if item['allocation_id'] == member['allocation_id']]
        return member, entry, group

    def test_start_killed_after_its_creation_receipt_was_written_adopts_that_receipt(self):
        import placement
        # What the kill left in the task and in the registry: the state, and whether the process proof is there.
        for save, left in ((1, [('creating', False), ('creating', False)]), (2, [('started', False), ('creating', False)]),
                           (4, [('started', True), ('started', False)])):
            with self.subTest(killed_before_save=save), self.after_the_start(61):
                world, task, argv, pid = self.killed_start('hc', save)
                creates = self.worker_creates(world)
                member, entry, _group = self.registered_member(task)
                self.assertEqual([(item['state'], 'hc_process_proof' in item) for item in (member, entry)], left)
                receipt = placement.creation_path(self.root, member)
                raw = receipt.read_bytes()
                self.assertNotIn('source', json.loads(raw))   # the answer of `hc run`, not one that recovery attested
                if entry['state'] == 'creating':
                    result = self.must_run('reconcile-start', task, '--owner', self.owner)
                    self.assertEqual(result['reconciliation']['reason'], 'matched_process_but_missing_hc_run_receipt')
                self.assert_no_second_worker(world, argv, creates)
                recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
                self.assertEqual((recovery['outcome'], recovery['creation'], recovery['process']['pid']),
                                 ('started', 'receipted', pid))
                member, entry, group = self.registered_member(task)
                self.assertEqual((member, member['state'], group['state']), (entry, 'ready', 'ready'))
                self.assertEqual((member['creation_receipt'], receipt.read_bytes()), (str(receipt), raw))
                self.assertIs(tasks.read_task(self.root, task)['attempts'][-1]['native_started'], True)
                self.assertEqual(self.worker_creates(world), creates)

    def test_a_creation_receipt_of_another_start_or_terminal_is_not_adopted(self):
        import placement
        with self.after_the_start(61):
            _world, task, _argv, pid = self.killed_start('hc', 1)
            self.must_run('reconcile-start', task, '--owner', self.owner)
            receipt = placement.creation_path(self.root, self.registered_member(task)[0])
            native = receipt.with_suffix('.native.json')
            raw, readback = receipt.read_bytes(), native.read_bytes()
            saved, item = json.loads(raw), json.loads(readback)
            for path, pattern, document in (
                    (receipt, 'left a different receipt', dict(saved, intent_sha256='f' * 64)),
                    (receipt, 'left a different receipt', dict(saved, schema='another')),
                    (receipt, 'left a different receipt', dict(saved, extra=True)),
                    (receipt, 'left a different receipt',
                     dict(saved, native_response=dict(saved['native_response'], address='t99'))),
                    (receipt, 'left a different receipt', dict(saved, native_response=[])),
                    (receipt, 'left a different receipt', [saved]),
                    (native, 'another terminal', dict(item, created_ms=item['created_ms'] + 1))):
                path.write_text(json.dumps(document))
                with self.subTest(changed=path.name, document=document):
                    self.assert_start_refused(task, pattern)
                receipt.write_bytes(raw)
                native.write_bytes(readback)
            recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
            self.assertEqual((recovery['outcome'], recovery['process']['pid']), ('started', pid))

    def test_a_registry_that_differs_by_more_than_the_answer_is_not_reconciled(self):
        import placement
        world, task, argv, _pid = self.killed_start('hc', 2)
        registry = placement.read_registry(self.root)
        member = self.registered_member(task)[0]
        for change in ({'label': 'another'}, {'state': 'started'}):
            changed = copy.deepcopy(registry)
            for item in changed['groups'][member['group_key']]['members']:
                if item['allocation_id'] == member['allocation_id']:
                    item.update(change)
            placement.save_registry(self.root, changed)
            with self.subTest(change=change), self.after_the_start(3600):
                self.assert_start_not_promoted(world, task, argv, 'lost creation response')

    def test_released_start_intent_is_never_promoted(self):
        world, task, argv, evidence = self.interrupted_release('save_task')
        saved = tasks.read_task(self.root, task)
        self.assertEqual(saved['attempts'][-1]['native_start']['state'], 'intent')
        # Neither the lease nor the process may be what refuses here.
        saved['attempts'][-1]['native_start'].pop('holder', None)
        tasks.save_task(self.root, saved)
        with self.after_the_start(3600):
            self.assert_refused('lost creation response', lambda: tasks.run(
                tasks.parser().parse_args(['reconcile-start', task, '--owner', self.owner]), self.root))
        self.assert_settles_and_reopens(world, task, argv, evidence)

    def test_worker_open_refuses_a_process_that_changed_during_publication(self):
        import placement
        world, task, argv, state = self.hc_claude_launch()
        original = placement.publish_created
        def publish(root, registry, group, member, backend):
            result = original(root, registry, group, member, backend)
            if state['processes']:
                time.sleep(.03)
                world.terminals[member['pane']]['foreground']['pid'] = self.inert_process().pid
                time.sleep(.03)
            return result
        with patch.object(placement, 'publish_created', publish):
            self.refused('process changed during publication', *argv)
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertTrue(attempt['start_unknown'])
        self.assertNotIn('native_started', attempt)
        self.assertEqual(list((self.root / task).glob('placement-1/*.start.json')), [])

    def test_recovered_hc_start_is_observed_received_and_accepted(self):
        world, task, _argv, state = self.hc_lost_publication()
        # The harness updates itself while the worker waits for its recovery.
        link = self.home / 'bin/claude'
        link.unlink()
        link.symlink_to(self.copied_native('native-next'))
        attempt = self.must_run('recover-start', task, '--owner', self.owner)['task']['attempts'][-1]
        self.renew_selection(task)
        def finish():
            world.terminals[attempt['pane']]['state'] = 'finished'
            state['processes'][0].terminate()
            state['processes'][0].wait()
        self.accept_recovered(task, attempt, finish)
        self.assertEqual(len(state['processes']), 1)

    def accept_recovered(self, task, attempt, finish):
        """A recovered Claude worker through running, observe, receive, check and accepted; it ends before the check."""
        from datetime import datetime, timezone
        self.must_run('update', task, '--owner', self.owner, '--state', 'running', '--note', 'x', '--evidence', 'x')
        session = attempt['launch_plan']['native_session_id']
        log = self.home / '.claude/projects' / re.sub(r'[^A-Za-z0-9-]', '-', str(self.repo)) / (session + '.jsonl')
        log.parent.mkdir(parents=True, exist_ok=True)
        row = dict(sessionId=session, cwd=str(self.repo), timestamp=datetime.now(timezone.utc).isoformat())
        log.write_text(''.join(json.dumps(item) + '\n' for item in (
            dict(row, type='user', message={'content': 'fixture prompt'}),
            dict(row, type='assistant', effort='high', message={'model': 'opus'}))))
        observed = self.must_run('observe', task, '--owner', self.owner, '--transcript', log,
                                 '--launch-prompt', 'fixture prompt')
        self.assertEqual(observed['observed'], {'model': 'opus', 'effort': 'high'})
        evidence, envelope = self.root / task / 'evidence.txt', self.root / task / 'envelope-1.json'
        evidence.write_text('pass\n')
        envelope.write_text(json.dumps({'task_id': task, 'attempt': 1, 'status': 'done', 'summary': 'ok',
            'artifacts': [str(evidence)], 'open_questions': [],
            'criteria': [{'criterion': 'fixture', 'status': 'pass', 'evidence': str(evidence)}]}))
        self.assertEqual(self.must_run('receive', task, '--owner', self.owner, '--file', envelope)['state'], 'reviewing')
        finish()
        self.must_run('check', task, '--owner', self.owner, '--file', evidence, '--exit-status', '0', '--note', 'x')
        check = tasks.read_task(self.root, task)['attempts'][-1]['checks'][-1]['id']
        accepted = self.must_run('update', task, '--owner', self.owner, '--state', 'accepted', '--note', 'verified',
                                 '--evidence', check, '--check', check)['task']
        self.assertEqual(accepted['state'], 'accepted')

    def start_files(self, task):
        """Every file of the task directory, so that a receipt left by a refusal shows."""
        return sorted(str(path.relative_to(self.root / task)) for path in (self.root / task).rglob('*'))

    def assert_start_refused(self, task, pattern):
        """recover-start refuses with `pattern`, changes no ledger record and leaves no new file."""
        def state():
            return ((self.root / task / 'task.json').read_bytes(), (self.root / 'worker-spaces.json').read_bytes(),
                    self.start_files(task))
        before = state()
        self.assert_refused(pattern, lambda: self.recover(task))
        self.assertEqual(state(), before)

    def herdr1_lost_start(self, kind):
        """A herdr1 worker-start whose `agent start` answer is lost while the worker keeps running."""
        if kind == 'agy':
            world, task, launch, _path, state = self.agy_bound()
        else:
            world = self.world('herdr1')
            if kind == 'codex':
                task, executable = self.auto_codex_task()
                prompt = self.fixture_prompts[task]
            else:
                task, executable, prompt = self.auto_claude_task(), NATIVE, 'fixture prompt'
            launch = self.must_run('launch-command', task, '--owner', self.owner, '--prompt', prompt)
            path = self.root / task / 'launch.json'
            path.write_text(json.dumps(launch))
            state = self.agy_native(world, launch, kind=kind, executable=executable)
            opened = self.must_run('worker-open', task, '--owner', self.owner, '--herdr-session', 'fixture',
                                   '--launch-file', path)['placement']
            self.must_run('bind', task, '--owner', self.owner, '--pane', opened['pane'],
                          '--terminal-id', opened['terminal_id'])
        # A process that predates the start intent, for the identity checks.
        early = self.inert_process()
        time.sleep(.05)
        state['lose_reply'] = True
        self.assert_refused('native response lost', lambda: self.worker_start(task))
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertTrue(attempt['start_unknown'])
        self.assertNotIn('native_started', attempt)
        return world, task, launch, state, early

    def assert_false_herdr1_workers_refused(self, world, task, state, early):
        """Every process or pane that is not the journaled start is refused, and nothing changes."""
        pane, argv = world.panes[-1], list(state['argv'])
        state['argv'] = argv + ['--print']
        self.assert_start_refused(task, 'argv differs from the frozen recipe')
        state['argv'] = argv
        state['pid'] = early.pid
        self.assert_start_refused(task, 'predates its start intent')
        state['pid'] = self.inert_process(self.copied_native('other-binary-' + task)).pid
        self.assert_start_refused(task, 'executable differs from the prepared binary')
        state['pid'] = None
        for field, value in (('name', 'another-agent'), ('agent', 'codex')):
            saved = pane[field]
            pane[field] = value
            self.assert_start_refused(task, 'native worker agent identity changed')
            pane[field] = saved
        state['shell_pid'] = early.pid
        self.assert_start_refused(task, 'shell is not the one')
        state['shell_pid'] = None

    def test_herdr1_recover_start_adopts_live_agy_worker_after_start_unknown(self):
        import placement
        world, task, _launch, state, early = self.herdr1_lost_start('agy')
        self.assert_false_herdr1_workers_refused(world, task, state, early)
        inspected = self.must_run('reconcile-start', task, '--owner', self.owner)
        self.assertEqual((inspected['reconciliation']['reason'], inspected['task']['state']),
                         ('matched_process_without_start_receipt', 'needs-user'))
        self.assertTrue(inspected['task']['attempts'][-1]['start_unknown'])
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['process']['pid']), ('started', state['process'].pid))
        self.assertEqual(hashlib.sha256(Path(recovery['receipt']).read_bytes()).hexdigest(), recovery['receipt_sha256'])
        self.renew_selection(task)
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        self.assertIs(attempt['native_started'], True)
        self.assertNotIn('start_unknown', attempt)
        self.assertTrue(attempt['native_start']['receipt'].endswith('.start.json'))
        self.assertTrue(placement.verify_started_attempt(self.root, saved, attempt))
        kinds = [item['kind'] for item in tasks.read_lineage_index(self.root, saved['origin'])['entries']]
        self.assertEqual(kinds[-5:], ['allocation_intent', 'allocated_shell', 'start_intent', 'ambiguous_start', 'start'])
        self.assert_start_refused(task, 'unknown herdr1 start')
        self.assertEqual(state['starts'], 1)

    def test_herdr1_recover_start_enables_receive_check_accepted(self):
        world, task, _launch, state, early = self.herdr1_lost_start('claude')
        self.refused('selection|start', 'update', task, '--owner', self.owner, '--state', 'running', '--note', 'x',
                     '--evidence', 'x')
        self.assert_false_herdr1_workers_refused(world, task, state, early)
        # The controller registers the same request again first; the recovery gives its reservation back.
        self.assertIsNone(self.renew_selection(task)['selection'].get('reservation'))
        result = self.must_run('recover-start', task, '--owner', self.owner)
        self.assertTrue(result['recovery']['reservation_restored'])
        self.assertEqual(result['task']['quota_selection']['reservation']['attempt'], 1)
        attempt = result['task']['attempts'][-1]
        def finish():
            state['process'].terminate()
            state['process'].wait()
        self.accept_recovered(task, attempt, finish)
        self.assertEqual(state['starts'], 1)

    def test_herdr1_recover_start_adopts_a_codex_worker_only_from_its_own_installation(self):
        import placement
        _world, task, _launch, state, _early = self.herdr1_lost_start('codex')
        installed = dict(self.codex_install)
        for field, value in (('launcher', '/another/codex.js'), ('launcher_version', '9.9.9')):
            self.codex_install[field] = value
            with self.subTest(changed=field):
                self.assert_start_refused(task, 'recovery Codex launcher installation changed')
            self.codex_install = dict(installed)
        self.renew_selection(task)
        result = self.must_run('recover-start', task, '--owner', self.owner)
        self.assertEqual((result['recovery']['outcome'], result['recovery']['process']['pid'], state['starts']),
                         ('started', state['process'].pid, 1))
        saved = tasks.read_task(self.root, task)
        self.assertTrue(placement.verify_started_attempt(self.root, saved, saved['attempts'][-1]))
        self.assertEqual(self.must_run('update', task, '--owner', self.owner, '--state', 'running', '--note', 'x',
                                       '--evidence', 'x')['task']['state'], 'running')

    def test_herdr1_recover_start_refuses_a_moved_pane(self):
        world, task, _launch, _state, _early = self.herdr1_lost_start('agy')
        pane, tabs = world.panes[-1], world.tabs
        home = pane['tab_id']
        # Herdr closes a tab whose last pane moved away; the pane keeps its ID and terminal.
        world.tabs = copy.deepcopy(tabs)
        world.tabs[pane['workspace_id']] = [item for item in tabs[pane['workspace_id']] if item['tab_id'] != home]
        pane['tab_id'] = world.tabs[pane['workspace_id']][0]['tab_id']
        self.assert_start_refused(task, 'moved or disappeared')
        pane['tab_id'], world.tabs = home, tabs
        self.assertEqual(self.must_run('recover-start', task, '--owner', self.owner)['recovery']['outcome'], 'started')

    def test_herdr1_recover_start_refuses_a_displaced_group(self):
        import placement
        _world, task, _launch, _state, _early = self.herdr1_lost_start('agy')
        registry = placement.read_registry(self.root)
        key = tasks.read_task(self.root, task)['attempts'][-1]['placement']['group_key']
        displaced = copy.deepcopy(registry)
        displaced['groups'][key]['state'] = 'displaced'
        placement.save_registry(self.root, displaced)
        self.assert_start_refused(task, 'allocation group is displaced')
        placement.save_registry(self.root, registry)
        self.assertEqual(self.must_run('recover-start', task, '--owner', self.owner)['recovery']['outcome'], 'started')

    def test_herdr1_recover_start_refuses_a_reused_shell_pid(self):
        # The pane shell ended and its PID now belongs to another process: same number, later start time.
        import placement
        _world, task, _launch, _state, _early = self.herdr1_lost_start('agy')
        shell = tasks.read_task(self.root, task)['attempts'][-1]['placement']['unused_shell']
        real = placement.procid.start_identity
        def reused(pid):
            return str(int(real(pid)) + 1) if pid == shell['pid'] else real(pid)
        with patch.object(placement.procid, 'start_identity', reused):
            self.assert_start_refused(task, 'shell is not the one')
        self.assertEqual(self.must_run('recover-start', task, '--owner', self.owner)['recovery']['outcome'], 'started')

    def test_herdr1_recover_start_refuses_another_scope_or_journal(self):
        _world, task, _launch, _state, _early = self.herdr1_lost_start('agy')
        original = tasks.read_task(self.root, task)
        def member(change):
            return lambda record: change(record['attempts'][-1]['placement'])
        def start(**change):
            return lambda record: record['attempts'][-1]['native_start'].update(change)
        def handed_off(record):
            record['history'].append({'at': 'x', 'handoff': {'from': self.owner, 'to': self.owner}})
        cases = [
            ('starting, running or needs-user', lambda record: record.update(state='reviewing')),
            ('unknown herdr1 start', lambda record: record['attempts'][-1].pop('start_unknown')),
            ('unknown herdr1 start', start(state='intent')),
            ('unknown herdr1 start', member(lambda item: item.update(state='creating'))),
            ('another owner epoch', handed_off),
            ('no ordered allocation, shell and intent journal', start(intent_token_sha256='f' * 64)),
            ('no ordered allocation, shell and intent journal', start(intent_boot_ticks=1)),
            ('no ordered allocation, shell and intent journal', start(selection_source_sha256='f' * 64)),
            ('no ordered allocation, shell and intent journal', member(lambda item: item['unused_shell'].update(pid=1))),
            ('no ordered allocation, shell and intent journal',
             member(lambda item: item['launch_binding'].update(recipe_sha256='f' * 64))),
            ('launch binding changed', member(lambda item: item['launch_binding'].update(sha256='f' * 64))),
        ]
        for pattern, change in cases:
            forged = copy.deepcopy(original)
            change(forged)
            tasks.save_task(self.root, forged)
            with self.subTest(pattern=pattern):
                self.assert_start_refused(task, pattern)
            tasks.save_task(self.root, original)
        import placement
        # The ledger itself refuses to save an agy task under another policy.
        self.assert_refused('auto-v1 attempt', lambda: placement.recover_herdr1_start(
            self.root, dict(copy.deepcopy(original), quota_policy='legacy')))
        self.assertEqual(self.must_run('recover-start', task, '--owner', self.owner)['recovery']['outcome'], 'started')

    def test_herdr1_recover_start_stopped_after_its_start_journal_is_refused(self):
        _world, task, _launch, _state, _early = self.herdr1_lost_start('agy')
        class Stopped(Exception):
            pass
        def stop(*_args, **_kwargs):
            raise Stopped('fixture stop')
        with patch.object(tasks, 'save_task', stop):
            self.assert_refused('fixture stop', lambda: self.recover(task))
        self.assertTrue(tasks.read_task(self.root, task)['attempts'][-1]['start_unknown'])
        self.assert_start_refused(task, 'no ordered allocation, shell and intent journal')

    def test_herdr1_recover_start_refuses_a_start_that_journaled_no_executable(self):
        # A start intent written before this version names no executable, so nothing binds the live process to it.
        append = tasks.append_lineage_index
        def older(root, origin, item, **kwargs):
            return append(root, origin, {key: value for key, value in item.items()
                                         if not key.startswith('native_executable')}, **kwargs)
        with patch.object(tasks, 'append_lineage_index', older):
            _world, task, _launch, _state, _early = self.herdr1_lost_start('agy')
        self.assert_start_refused(task, 'names no native executable')

    def test_herdr1_reconcile_start_reports_an_unproven_worker_without_adopting_it(self):
        _world, task, _launch, state, early = self.herdr1_lost_start('agy')
        state['pid'] = early.pid
        result = self.must_run('reconcile-start', task, '--owner', self.owner)
        self.assertEqual((result['reconciliation']['status'], result['reconciliation']['reason'], result['task']['state']),
                         ('needs-user', 'herdr1_reconciliation_unverified', 'needs-user'))
        self.assertIn('predates', result['reconciliation']['detail'])
        self.assertTrue(result['task']['attempts'][-1]['start_unknown'])
        self.assertNotIn('native_started', result['task']['attempts'][-1])

    def hc_lost_creation(self, kind='claude'):
        """hc worker-open whose `hc run` answer is lost after the terminal and its worker exist."""
        world, task, argv, state = self.hc_claude_launch(kind)
        early = self.inert_process()
        time.sleep(.05)
        state['lose_reply'] = True
        self.assert_refused('native response lost', lambda: tasks.run(tasks.parser().parse_args(argv), self.root))
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertTrue(attempt['start_unknown'])
        self.assertNotIn('creation_receipt', attempt['placement'])
        terminal = next(item for item in world.terminals.values()
                        if item['labels'].get('cos.allocation') == attempt['placement']['allocation_id'])
        terminal['status'] = {'state': 'working'}
        return world, task, state, early, terminal

    def test_hc_recover_start_accepts_working_status_and_attested_lost_receipt(self):
        import placement
        # A worker in the middle of its turn, with every receipt that worker-open saves.
        world, task, _argv, state = self.hc_lost_publication()
        terminal = world.terminals[tasks.read_task(self.root, task)['attempts'][-1]['pane']]
        terminal['status'] = {'state': 'blocked'}
        self.assert_start_refused(task, 'idle, done or working')
        terminal['status'] = {'state': 'working'}
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['hc_status'], len(state['processes'])), ('started', 'working', 1))

        # `hc run` started the worker, but its answer never arrived: no creation receipt and no process proof.
        world, task, state, early, terminal = self.hc_lost_creation()
        genuine = copy.deepcopy(terminal)
        worker = state['processes'][0]
        time.sleep(.03)
        twin = self.inert_process()
        other = self.inert_process(self.copied_native('other-binary-' + task))
        def foreground(pid, argv=state['argv']):
            return {'foreground': {'pid': pid, 'argv': list(argv)}}
        false_workers = [
            ('predates or cannot bind the intent', {'created_ms': terminal['created_ms'] - 3600000}),
            ('another process than the one hc started', foreground(twin.pid)),
            ('predates intent', dict(foreground(early.pid), pid=early.pid)),
            ('executable differs from the prepared binary', dict(foreground(other.pid), pid=other.pid)),
            ('argv differs from the frozen recipe', foreground(worker.pid, state['argv'] + ['--print'])),
            ('identity/labels/notification differs', {'name': 'another-name'}),
            ('identity/labels/notification differs', {'cwd': '/another'}),
            ('identity/labels/notification differs', {'argv': ['/usr/bin/env', 'claude']}),
            ('exactly one hc terminal', {'labels': dict(terminal['labels'], **{'cos.allocation': 'f' * 32})}),
            ('labels differ', {'labels': dict(terminal['labels'], **{'cos.extra': 'x'})}),
            ('not live', {'state': 'finished'}),
            ('idle, done or working', {'status': {'state': 'blocked'}}),
            ('idle, done or working', {'status': None}),
        ]
        for pattern, change in false_workers:
            terminal.update(copy.deepcopy(change))
            with self.subTest(pattern=pattern, change=sorted(change)):
                self.assert_start_refused(task, pattern)
            terminal.clear()
            terminal.update(copy.deepcopy(genuine))
        world.terminals['tduplicate'] = dict(copy.deepcopy(genuine), address='tduplicate')
        self.assert_start_refused(task, 'exactly one hc terminal')
        world.terminals.pop('tduplicate')
        self.assertEqual(self.must_run('reconcile-start', task, '--owner', self.owner)['reconciliation']['reason'],
                         'matched_process_but_missing_hc_run_receipt')

        self.renew_selection(task)
        result = self.must_run('recover-start', task, '--owner', self.owner)
        recovery, attempt = result['recovery'], result['task']['attempts'][-1]
        self.assertEqual((recovery['outcome'], recovery['layout'], recovery['process']['pid'], recovery['creation']),
                         ('started', 'placed', worker.pid, 'attested'))
        self.assertEqual(attempt['pane'], genuine['address'])
        registered = placement.read_registry(self.root)['groups'][attempt['placement']['group_key']]
        self.assertIn(attempt['placement'], registered['members'])
        def finish():
            world.terminals[attempt['pane']]['state'] = 'finished'
            worker.terminate()
            worker.wait()
        self.accept_recovered(task, attempt, finish)
        self.assertEqual(len(state['processes']), 1)

    def test_hc_lost_receipt_recovery_refuses_a_changed_allocation_or_group(self):
        import placement
        _world, task, _state, _early, _terminal = self.hc_lost_creation()
        original, registry = tasks.read_task(self.root, task), placement.read_registry(self.root)
        key = original['attempts'][-1]['placement']['group_key']
        def group(change):
            def apply(_record, spaces):
                change(spaces['groups'][key])
            return apply
        cases = [
            ('current ready generation', group(lambda item: item.update(state='displaced'))),
            ('current ready generation', group(lambda item: item.update(generation=item['generation'] + 1))),
            ('current ready generation', group(lambda item: item.update(reconciliation={'x': 1}))),
            ('differs from its registry record', group(lambda item: item['members'][-1].update(label='foreign'))),
            ('differs from its registry record', group(lambda item: item['members'].pop())),
            ('intent scope changed', lambda record, _spaces: record['attempts'][-1]['native_start'].update(intent_boot_ticks=1)),
            ('intent scope changed',
             lambda record, _spaces: record['attempts'][-1]['native_start'].update(selection_source_sha256='f' * 64)),
            ('already records a native start', lambda record, _spaces: record['attempts'][-1].update(native_started=True)),
            ('already records a native start',
             lambda record, _spaces: record['attempts'][-1]['native_start'].update(receipt='/another/start.json')),
        ]
        for pattern, change in cases:
            record, spaces = copy.deepcopy(original), copy.deepcopy(registry)
            change(record, spaces)
            tasks.save_task(self.root, record)
            placement.save_registry(self.root, spaces)
            with self.subTest(pattern=pattern):
                self.assert_start_refused(task, pattern)
            tasks.save_task(self.root, original)
            placement.save_registry(self.root, registry)
        member = original['attempts'][-1]['placement']
        read = tasks.read_lineage_index
        def started(root, origin):
            index = read(root, origin)
            return dict(index, entries=[*index['entries'], dict(index['entries'][-1], kind='start')])
        with patch.object(tasks, 'read_lineage_index', started):
            self.assert_start_refused(task, 'no ordered allocation and intent journal')
        (self.root / task / 'placement-1' / (member['allocation_id'] + '.json')).write_text('{"foreign": true}\n')
        self.assert_start_refused(task, 'left a different receipt')

    def test_hc_lost_receipt_recovery_refuses_a_changed_launch_before_it_writes(self):
        _world, task, state, _early, _terminal = self.hc_lost_creation()
        launch = self.root / task / 'launch.json'
        original = launch.read_bytes()
        # The same recipe in other bytes: only the hash of the file tells.
        launch.write_bytes(original + b'\n')
        self.assert_start_refused(task, 'launch file changed')
        launch.write_bytes(original)
        # The launch file is unchanged, but the recipe takes PATH from the caller.
        with patch.dict(os.environ, {'PATH': os.environ['PATH'] + os.pathsep + '/another'}):
            self.assert_start_refused(task, 'recipe changed')
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['process']['pid']), ('started', state['processes'][0].pid))

    def test_hc_lost_receipt_recovery_adopts_a_codex_worker_only_from_its_own_installation(self):
        _world, task, state, _early, _terminal = self.hc_lost_creation('codex')
        installed = dict(self.codex_install)
        for field, value in (('launcher', '/another/codex.js'), ('launcher_version', '9.9.9')):
            self.codex_install[field] = value
            with self.subTest(changed=field):
                self.assert_start_refused(task, 'reconciliation Codex launcher changed')
            self.codex_install = dict(installed)
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['creation'], recovery['process']['pid']),
                         ('started', 'attested', state['processes'][0].pid))

    def test_hc_lost_receipt_recovery_refuses_a_placed_or_controller_terminal_before_it_writes(self):
        import placement
        world, task, _state, _early, terminal = self.hc_lost_creation()
        empty = copy.deepcopy(world.doc)
        self.place_leaf(world, 0, 'elsewhere', terminal['address'])
        self.assert_start_refused(task, 'already in the document')
        world.doc = copy.deepcopy(empty)
        # Another terminal in the worker space: the tab write would refuse this document.
        owned = next(index for index, item in enumerate(world.doc['spaces']) if item['id'] != 'owner')
        self.place_leaf(world, owned, 'foreign', 't99')
        self.assert_start_refused(task, 'foreign/unreceipted terminal in owned space')
        world.doc = empty
        original = tasks.read_task(self.root, task)
        space = placement.read_registry(self.root)['groups'][original['attempts'][-1]['placement']['group_key']]['workspace_id']
        with patch.object(placement, 'controller_spaces', return_value={space}):
            self.assert_start_refused(task, 'controller space is forbidden')
        drifted = copy.deepcopy(original)
        drifted['attempts'][-1]['placement_drift'] = {'pane': 'elsewhere'}
        tasks.save_task(self.root, drifted)
        self.assert_start_refused(task, 'different placement drift')
        tasks.save_task(self.root, original)
        self.assertEqual(self.must_run('recover-start', task, '--owner', self.owner)['recovery']['outcome'], 'started')

    def test_hc_lost_receipt_recovery_continues_without_a_tab_after_a_lost_publication(self):
        world, task, state, _early, _terminal = self.hc_lost_creation()
        original = world.rpc
        def rpc(method, params):
            if method == 'doc.set':
                raise TimeoutError('layout write lost')
            return original(method, params)
        with patch.object(world, 'rpc', rpc):
            self.assert_refused('publication timeout', lambda: self.recover(task))
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertTrue(attempt['start_unknown'])
        self.assertTrue(attempt['placement']['creation_receipt'] and attempt['placement']['hc_process_proof'])
        self.assertFalse(any(name.endswith('.start.json') for name in self.start_files(task)))
        document = copy.deepcopy(world.doc)
        recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
        self.assertEqual((recovery['outcome'], recovery['creation'], recovery['layout'], recovery['process']['pid']),
                         ('started', 'receipted', 'absent', state['processes'][0].pid))
        self.assertEqual((world.doc, len(state['processes'])), (document, 1))

    def test_hc_lost_receipt_recovery_finishes_after_a_stop_at_any_save(self):
        import placement
        class Stopped(Exception):
            pass
        for name, module in (('save_registry', placement), ('save_task', tasks)):
            with self.subTest(stopped_at=name):
                _world, task, state, _early, _terminal = self.hc_lost_creation()
                def stop(*_args, **_kwargs):
                    raise Stopped('fixture stop')
                with patch.object(module, name, stop):
                    self.assert_refused('fixture stop', lambda: self.recover(task))
                self.assertNotIn('native_started', tasks.read_task(self.root, task)['attempts'][-1])
                recovery = self.must_run('recover-start', task, '--owner', self.owner)['recovery']
                self.assertEqual((recovery['outcome'], recovery['process']['pid'], len(state['processes'])),
                                 ('started', state['processes'][0].pid, 1))

    def test_slow_recheck_does_not_use_up_the_publication_deadline(self):
        import placement
        world, task, _worker = self.live_worker('hc')
        member = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        group = placement.read_registry(self.root)['groups'][member['group_key']]
        backend = self.authorization(task, 'hc')['backend']
        self.drop_leaf(world, member['pane'])
        clock = [0]
        def enter(connection):
            connection.deadline = clock[0] + 10
            return connection
        def request(connection, method, params):
            if clock[0] >= connection.deadline:
                raise TimeoutError('document connection exceeded ten seconds')
            return world.rpc(method, params)
        def recheck():
            clock[0] += 11
        backend.before_mutation = recheck
        sets = len([call for call in world.calls if call[:2] == ['rpc', 'doc.set']])
        with patch.object(placement.Connect, '__enter__', enter), patch.object(placement.Connect, 'request', request):
            try:
                backend.publish(group, member)
            except (ValueError, OSError) as error:
                sent = len([call for call in world.calls if call[:2] == ['rpc', 'doc.set']]) - sets
                self.fail('publication failed with %d layout writes sent: %s' % (sent, error))
        self.assertEqual(clock, [11])
        self.assertIn(member['pane'], [address for space in world.doc['spaces'] for tab in space['tabs']
                                       for _, address in placement.leaves(tab['root'])])

    def test_hc_member_without_a_layout_leaf_is_not_a_moved_member(self):
        import placement
        world, task, _worker = self.live_worker('hc')
        record = tasks.read_task(self.root, task)['attempts'][-1]
        member = record['placement']
        def binding():
            return placement.validate_binding(self.root, tasks.read_task(self.root, task), record,
                                              member['pane'], member['terminal_id'])
        self.drop_leaf(world, member['pane'])
        try:
            binding()
            sibling = self.open(self.task('hc'), 'hc')['placement']
        except ValueError as error:
            self.fail('a live terminal without a leaf was treated as moved: ' + str(error))
        group = placement.read_registry(self.root)['groups'][member['group_key']]
        self.assertEqual((sibling['generation'], group['state'], group.get('drift')), (1, 'ready', None))
        # The same terminal shown somewhere else is a move, for the binding and for the group.
        self.place_leaf(world, 0, 'elsewhere', member['pane'])
        with self.assertRaisesRegex(ValueError, 'allocation moved or disappeared'):
            binding()
        with self.assertRaisesRegex(ValueError, 'live member was moved'):
            self.open(self.task('hc'), 'hc')
        group = placement.read_registry(self.root)['groups'][member['group_key']]
        self.assertEqual((group['state'], group['drift']['workspace_id'], group['drift']['tab_id']),
                         ('displaced', 'owner', 'elsewhere'))
        self.drop_leaf(world, member['pane'])
        with self.assertRaisesRegex(ValueError, 'allocation group is displaced'):
            binding()

    def test_finished_hc_worker_settles_and_interrupts_after_its_leaf_vanished(self):
        import placement
        try:
            task, opened, _reads = self._finished_hc_agy(self.AGY_CREDIT_SCREEN, drop_leaf=True)
            _captured, episode = self._interrupt_from_inspection(task)
        except ValueError as error:
            self.fail('a finished terminal without a leaf was refused: ' + str(error))
        self.assertEqual((episode['harness'], episode['state']), ('agy', 'question_delivery_pending'))
        world, saved = self.native_world, tasks.read_task(self.root, task)
        self.assertTrue(placement.verify_lineage_settled(self.root, saved))
        terminal = copy.deepcopy(world.terminals[opened['pane']])
        for name, change, message in [
                ('shown elsewhere', lambda: self.place_leaf(world, 0, 'elsewhere', opened['pane']), 'was moved'),
                ('replaced', lambda: world.terminals[opened['pane']].update(created_ms=1), 'native identity'),
                ('live again', lambda: world.terminals[opened['pane']].update(state='live'), 'has not finished')]:
            with self.subTest(case=name):
                change()
                with self.assertRaisesRegex(ValueError, message):
                    placement.verify_stopped_attempt(self.root, saved, saved['attempts'][-1])
            self.drop_leaf(world, opened['pane'])
            world.terminals[opened['pane']] = copy.deepcopy(terminal)

    def reviewed(self, task):
        """Give a started attempt the observation, envelope and passing check that acceptance needs."""
        document = tasks.read_task(self.root, task)
        evidence = self.root / task / 'check.log'
        evidence.write_text('pass\n')
        attempt = document['attempts'][-1]
        document.update(state='reviewing', envelope_receipt='receipt-1',
                        envelope={'status': 'done', 'criteria': [{'criterion': 'fixture', 'status': 'pass'}]})
        attempt.update(observed_model=attempt['requested_model'], observed_effort=attempt['effort'],
                       checks=[{'id': 'check-1', 'exit_status': 0, 'passed': True, 'envelope_receipt': 'receipt-1',
                                'file': str(evidence)}])
        tasks.save_task(self.root, document)
        return ['update', task, '--owner', self.owner, '--note', 'verified', '--evidence', 'check-1', '--state']

    def test_accept_needs_the_recorded_start_but_not_a_located_worker(self):
        import placement
        world, task, argv, _state = self.hc_claude_launch()
        opened = self.must_run(*argv)['placement']
        update = self.reviewed(task)
        registry = placement.read_registry(self.root)
        registry['groups'][opened['group_key']]['state'] = 'displaced'
        placement.save_registry(self.root, registry)
        self.refused('allocation group is displaced', *update, 'reviewing')
        self.drop_leaf(world, opened['pane'])
        world.terminals[opened['pane']]['state'] = 'finished'
        self.refused('moved or disappeared', *update, 'reviewing')
        accept = [*update, 'accepted', '--check', 'check-1']
        saved = tasks.read_task(self.root, task)
        controller = world.proof
        world.proof = dict(controller, terminal_id=opened['pane'], owner='hc:fixture#' + opened['pane'])
        self.refused('verified controller owner', *accept)
        world.proof = controller
        start = Path(saved['attempts'][-1]['native_start']['receipt'])
        raw = start.read_bytes()
        start.write_bytes(raw + b' ')
        self.refused('hc start receipt changed', *accept)
        start.write_bytes(raw)
        unknown = copy.deepcopy(saved)
        unknown['attempts'][-1]['start_unknown'] = True
        tasks.save_task(self.root, unknown)
        self.refused('hc native start is not verified', *accept)
        unchecked = copy.deepcopy(saved)
        unchecked['attempts'][-1]['checks'][0]['exit_status'] = 1
        tasks.save_task(self.root, unchecked)
        with self.assertRaises(ValueError):
            tasks.run(tasks.parser().parse_args(accept), self.root)
        tasks.save_task(self.root, saved)
        self.assertEqual(self.must_run(*accept)['task']['state'], 'accepted')

    def test_accept_checks_the_recorded_herdr_start_after_its_pane_closed(self):
        world, task, _launch, _state = self.agy_started()
        pane = tasks.read_task(self.root, task)['attempts'][-1]['pane']
        accept = [*self.reviewed(task), 'accepted', '--check', 'check-1']
        world.panes = [item for item in world.panes if item['pane_id'] != pane]
        start = Path(tasks.read_task(self.root, task)['attempts'][-1]['native_start']['receipt'])
        raw = start.read_bytes()
        start.write_bytes(raw + b' ')
        self.refused('native start receipt changed', *accept)
        start.write_bytes(raw)
        self.assertEqual(self.must_run(*accept)['task']['state'], 'accepted')

    def test_worker_refused_by_a_displaced_group_opens_after_the_group_is_restored(self):
        import placement
        world, task, argv, state = self.hc_claude_launch()
        sibling = self.open(self.task('hc'), 'hc')['placement']
        self.drop_leaf(world, sibling['pane'])
        registry = placement.read_registry(self.root)
        registry['groups'][sibling['group_key']].update(state='displaced', drift=dict(
            allocation_id=sibling['allocation_id'], pane=sibling['pane'], workspace_id=None, tab_id=None))
        placement.save_registry(self.root, registry)
        self.refused('displaced group needs explicit reconciliation', *argv)
        self.must_run('group-restore', '--owner', self.owner, '--hc-session', 'fixture',
                      '--group-key', sibling['group_key'], '--generation', '1')
        saved = tasks.read_task(self.root, task)
        self.assertEqual(saved['attempts'][-1]['placement']['state'], 'reserved')
        for key in ('issued_at', 'expires_at'):
            saved['quota_selection']['decision'][key] -= 120
        tasks.save_task(self.root, saved)
        self.refused('lease expired', *argv)
        self.renew_selection(task)
        workers = len(state['processes'])
        opened = self.must_run(*argv)['placement']
        self.assertEqual((opened['generation'], opened['allocation_id'], len(state['processes']) - workers),
                         (1, saved['attempts'][-1]['placement']['allocation_id'], 1))
        attempt = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertTrue(attempt['native_started'])

    def test_group_restore_undoes_only_a_displacement_without_a_location(self):
        import placement
        world, task, _argv, _state = self.hc_lost_publication()
        member = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        key = member['group_key']
        # The record that the former location rule left for an unpublished live member.
        displaced = placement.read_registry(self.root)
        displaced['groups'][key].update(state='displaced', drift=dict(allocation_id=member['allocation_id'],
            pane=member['pane'], workspace_id=None, tab_id=None))
        placement.save_registry(self.root, displaced)
        restore = ['group-restore', '--owner', self.owner, '--hc-session', 'fixture', '--group-key', key,
                   '--generation', '1']
        waiting = self.task('hc')
        with self.assertRaisesRegex(ValueError, 'displaced group needs explicit reconciliation'):
            self.open(waiting, 'hc')
        before, doc = self.native_mutations(world), copy.deepcopy(world.doc)
        self.refused('this exact generation', *restore[:-1], '2')
        core, world.core = world.core, 'replacement'
        self.refused('this exact generation', *restore)
        world.core = core
        foreign = copy.deepcopy(displaced)
        foreign['groups'][key]['creator_owner'] = 'hc:fixture#t9'
        placement.save_registry(self.root, foreign)
        self.refused('only the verified creator', *restore)
        for name, change in [
                ('a real location', lambda group: group['drift'].update(workspace_id='owner', tab_id='elsewhere')),
                ('a failed readback', lambda group: group.update(drift=dict(
                    allocation_id=member['allocation_id'], pane=None, reason='changed'))),
                ('an anchor displacement', lambda group: group.pop('drift')),
                ('another terminal', lambda group: group['drift'].update(pane='t999')),
                ('a recorded reconciliation', lambda group: group.update(reconciliation={'id': 'x'})),
                ('a ready group', lambda group: group.update(state='ready'))]:
            changed = copy.deepcopy(displaced)
            change(changed['groups'][key])
            placement.save_registry(self.root, changed)
            with self.subTest(record=name):
                self.refused('recorded without a location', *restore)
                self.assertEqual(placement.read_registry(self.root), changed)
        # The record alone is not enough: the terminal must not have moved since.
        placement.save_registry(self.root, displaced)
        self.place_leaf(world, 0, 'elsewhere', member['pane'])
        self.refused('live member was moved', *restore)
        moved = placement.read_registry(self.root)['groups'][key]
        self.assertEqual((moved['state'], moved['drift']['tab_id']), ('displaced', 'elsewhere'))
        world.doc = doc
        placement.save_registry(self.root, displaced)
        self.assertTrue(self.must_run(*restore)['restored'])
        group = placement.read_registry(self.root)['groups'][key]
        self.assertEqual((group['state'], group.get('drift'), group['restorations'][0]['drift']['pane']),
                         ('ready', None, member['pane']))
        self.assertEqual(self.native_mutations(world), before)
        self.assertEqual(self.open(waiting, 'hc')['placement']['generation'], 1)

    def test_placement_agy_default_recipe_exact_first_and_resume_argv(self):
        world = self.world('herdr1')
        task = self.auto_agy_task()
        try:
            launch, path = self.agy_launch(task)
        except (ValueError, KeyError) as error:
            self.fail('valid agy launch-command was refused: ' + str(error))
        saved = tasks.read_task(self.root, task)['attempts'][-1]
        log = str(self.root / task / 'agy-cli-1.log')
        self.assertEqual(launch['argv'], ['agy', '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium',
                                          '--log-file', log, '--prompt-interactive', 'fixture prompt'])
        self.assertEqual((saved.get('original_launch_request') or {}).get('prompt'), 'fixture prompt')
        tampered = {
            'positional prompt': lambda a: a[:-2] + ['fixture prompt'],
            'missing -i flag': lambda a: a[:-2] + ['fixture prompt', 'fixture prompt'],
            'duplicate interactive prompt': lambda a: a + ['--prompt-interactive', 'fixture prompt'],
            'changed prompt': lambda a: a[:-1] + ['other prompt'],
            'log path': lambda a: a[:6] + [str(self.root / 'elsewhere.log')] + a[7:],
            'invented UUID': lambda a: a[:1] + ['--conversation', str(uuid.uuid4())] + a[1:],
            'print mode': lambda a: a + ['--print'],
        }
        for name, change in tampered.items():
            bad = self.root / task / ('bad-%d.json' % len(world.calls))
            bad.write_text(json.dumps(dict(launch, argv=change(list(launch['argv'])))))
            with self.subTest(recipe=name), self.assertRaisesRegex(ValueError, 'agy launch recipe differs'):
                tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                    '--herdr-session', 'fixture', '--launch-file', str(bad)]), self.root)
            self.assertEqual(self.creates(world), [])
        with self.assertRaisesRegex(ValueError, 'frozen'):
            self.agy_launch(task, 'a different first prompt', 'other.json')
        # Resume: the allocator recipe for a new tab must carry the same native UUID and the
        # distinct frozen turn; the original first request is never replaced.
        import placement
        session = str(uuid.uuid4())
        current = tasks.read_task(self.root, task)
        resumed = dict(current['attempts'][-1], number=2, reuse=True, resume_session=session,
                       turn_launch_request={'prompt': 'resume turn'})
        resumed.pop('original_launch_request', None)
        current['attempts'].append(resumed)
        expected = ['agy', '--conversation', session, '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium',
                    '--log-file', str(self.root / task / 'agy-cli-2.log'), '--prompt-interactive', 'resume turn']
        recipe = dict(launch, argv=expected)
        good = self.root / task / 'resume.json'
        good.write_text(json.dumps(recipe))
        args = type('Args', (), {'hc_session': None, 'launch_file': str(good)})()
        try:
            self.assertEqual(placement.launch_recipe(self.root, current, resumed, args)['argv'], expected)
        except ValueError as error:
            self.fail('valid same-UUID resume recipe was refused: ' + str(error))
        for name, argv in {'other UUID': expected[:2] + [str(uuid.uuid4())] + expected[3:],
                           'no UUID': expected[:1] + expected[3:],
                           'first prompt resent': expected[:-1] + ['fixture prompt'],
                           'codex resume syntax': ['agy', 'resume', session] + expected[3:]}.items():
            bad = self.root / task / ('resume-bad-%s.json' % name.replace(' ', '-'))
            bad.write_text(json.dumps(dict(recipe, argv=argv)))
            args.launch_file = str(bad)
            with self.subTest(resume=name), self.assertRaisesRegex(ValueError, 'agy launch recipe differs'):
                placement.launch_recipe(self.root, current, resumed, args)
        self.assertEqual(current['attempts'][0]['original_launch_request']['prompt'], 'fixture prompt')

    def test_process_facts_records_agy_conversation_uuid(self):
        import placement
        session = str(uuid.uuid4())
        facts = placement.process_facts(['agy', '--conversation', session, '--model', 'gemini-4-hydrogen-medium',
                                         '--effort', 'medium', '--prompt-interactive', 'turn'])
        self.assertEqual((facts['program'], facts['native_session']), ('agy', session))
        for argv in (['agy', '--conversation', session.upper()], ['agy', '--conversation', 'not-a-uuid'],
                     ['agy', '--conversation=' + session], ['agy', '--model', session]):
            with self.subTest(argv=argv):
                self.assertIsNone(placement.process_facts(argv)['native_session'])
        self.assertIsNone(placement.process_facts(['agy', '--model', 'm', '--prompt-interactive', 'x'])['native_session'])

    def test_live_started_argv_must_equal_frozen_recipe(self):
        import placement
        world, task, launch, state = self.agy_started()
        saved = tasks.read_task(self.root, task)
        self.assertEqual(saved['attempts'][-1]['native_start']['state'], 'started')
        try:
            self.assertTrue(placement.verify_started_attempt(self.root, saved, saved['attempts'][-1]))
            placement.verify_agy_started(self.root, saved, saved['attempts'][-1])
        except ValueError as error:
            self.fail('valid live agy argv was refused: ' + str(error))
        argv = list(launch['argv'])
        drifts = {
            'auto mode': argv + ['--mode', 'auto'],
            'permission bypass': argv[:1] + ['--dangerously-skip-permissions'] + argv[1:],
            'wrong effort': [value if value != 'medium' else 'high' for value in argv],
            'print': argv + ['--print'],
            'continue': argv + ['--continue'],
            'resume alias': argv[:1] + ['--resume', str(uuid.uuid4())] + argv[1:],
        }
        for name, live in drifts.items():
            state['argv'] = live
            with self.subTest(drift=name):
                with self.assertRaisesRegex(ValueError, 'argv differs'):
                    placement.verify_started_attempt(self.root, saved, saved['attempts'][-1])
                with self.assertRaisesRegex(ValueError, 'argv differs|not verified'):
                    placement.verify_agy_started(self.root, saved, saved['attempts'][-1])
                with self.assertRaises(ValueError):
                    tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'running',
                        '--note', 'x', '--evidence', 'x']), self.root)
        state['argv'] = argv
        self.assertEqual(tasks.read_task(self.root, task)['state'], saved['state'])
        self.assertEqual(state['starts'], 1)

    def test_bind_requires_allocator_placement_and_native_start_receipt(self):
        import placement
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task)
        state = self.agy_native(world, launch)
        for pane in ('w1:p1', 'machine:remote#w9:p9', 'w42:p42'):
            with self.subTest(raw=pane), self.assertRaisesRegex(ValueError, 'receipted allocation'):
                tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', pane,
                    '--terminal-id', 'raw']), self.root)
        self.assertIsNone(tasks.read_task(self.root, task)['attempts'][-1].get('pane'))
        opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)['placement']
        bound = tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', opened['pane'],
            '--terminal-id', opened['terminal_id']]), self.root)['task']
        self.assertEqual(bound['attempts'][-1]['binding_state'], 'allocated_not_started')
        transcript = self.root / task / 'transcript.jsonl'
        transcript.write_text('{}\n')
        for argv in (['update', task, '--owner', self.owner, '--state', 'running', '--note', 'x', '--evidence', 'x'],
                     ['observe', task, '--owner', self.owner, '--transcript', str(transcript)]):
            with self.subTest(command=argv[0]), self.assertRaisesRegex(ValueError, 'allocated shell has not started'):
                tasks.run(tasks.parser().parse_args(argv), self.root)
        self.assertEqual(state['starts'], 0)
        # Without a native start receipt the attempt is never treated as a started worker.
        current = tasks.read_task(self.root, task)
        current['attempts'][-1]['binding_state'] = 'native_started'
        tasks.save_task(self.root, current)
        with self.assertRaises(ValueError):
            placement.verify_agy_started(self.root, current, current['attempts'][-1])
        with self.assertRaises(ValueError):
            tasks.run(tasks.parser().parse_args(['update', task, '--owner', self.owner, '--state', 'running',
                '--note', 'x', '--evidence', 'x']), self.root)

    def test_agy_running_executable_drift_revokes_observation(self):
        import agy
        import placement
        world, task, launch, state = self.agy_started()
        saved = tasks.read_task(self.root, task)
        attempt = saved['attempts'][-1]
        attempt['observed_model'], attempt['observed_effort'] = 'gemini-4-hydrogen-medium', 'medium'
        tasks.save_task(self.root, saved)
        transcript = self.root / task / 'transcript.jsonl'
        transcript.write_text('{}\n')
        pristine = copy.deepcopy(tasks.read_task(self.root, task))
        def observe_revokes(reason):
            # Each drift starts from the valid started state; a refusal also drops the selection.
            tasks.save_task(self.root, copy.deepcopy(pristine))
            with self.assertRaisesRegex(ValueError, reason):
                tasks.run(tasks.parser().parse_args(['observe', task, '--owner', self.owner,
                    '--transcript', str(transcript)]), self.root)
            current = tasks.read_task(self.root, task)['attempts'][-1]
            self.assertIsNone(current['observed_model'])
            self.assertIsNone(current['observed_effort'])
        # A different live PID (another process with the same argv) is not the attested start.
        other = subprocess.Popen([str(NATIVE), '60'], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.terminate)
        state['pid'] = other.pid
        observe_revokes('identity or start ordering changed')
        state['pid'] = None
        # The frozen catalog binary changing on disk is drift even with an unchanged recipe hash.
        catalog = Path(saved['attempts'][-1]['default_launch_plan']['catalog_path'])
        document = json.loads(catalog.read_text())
        replacement = self.home / 'replaced-agy'
        replacement.write_bytes(b'replaced native fixture')
        replacement.chmod(0o700)
        document['executable'] = str(replacement)
        document['executable_stat'] = agy.executable_stat(replacement)
        catalog.write_text(json.dumps(document))
        observe_revokes('catalog or native executable changed')
        with self.assertRaises(ValueError):
            placement.verify_agy_started(self.root, tasks.read_task(self.root, task), tasks.read_task(self.root, task)['attempts'][-1])

    def test_agy_plan_and_route_must_match_selected_attempt(self):
        world = self.world('herdr1')
        task = self.auto_agy_task(reserve=False)
        other_plan = self.root / task / 'other-plan.json'
        other_plan.write_text(self.agy_plan_file.read_text())
        mismatches = {'model': dict(model='gemini-4-hydrogen-high'),
                      'effort': dict(effort='high'), 'profile': dict(profile='writing'),
                      'default-plan path': dict(plan=str(other_plan))}
        for name, override in mismatches.items():
            with self.subTest(reserve=name), self.assertRaisesRegex(ValueError, 'differs from its registered quota selection'):
                tasks.run(tasks.parser().parse_args(self.agy_reserve_argv(task, **override)), self.root)
        for route in ('agent', 'herdr'):
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, 'local hc or herdr1'):
                tasks.run(tasks.parser().parse_args(self.agy_reserve_argv(task, route=route)), self.root)
        self.assertEqual(tasks.read_task(self.root, task)['attempts'], [])
        try:
            tasks.run(tasks.parser().parse_args(self.agy_reserve_argv(task)), self.root)
        except ValueError as error:
            self.fail('selected agy reservation was refused: ' + str(error))
        import agy
        import placement
        pristine = copy.deepcopy(tasks.read_task(self.root, task))
        fields = (('cwd', str(self.home)), ('profile', 'writing'), ('model', 'gemini-4-hydrogen-high'),
                  ('effort', 'high'), ('task_id', 'ffffffffffffffff'), ('harness', 'claude'),
                  ('route', 'hc'), ('catalog_sha256', 'f' * 64))
        for field, value in fields:
            changed = copy.deepcopy(pristine)
            changed['attempts'][-1]['default_launch_plan'][field] = value
            tasks.save_task(self.root, changed)
            with self.subTest(launch=field), self.assertRaisesRegex(
                    ValueError, 'differs from (task|registered selection)|catalog or native executable changed'):
                tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
            # The frozen-plan verifier itself refuses each field, independent of the selection binding.
            with self.subTest(frozen=field), self.assertRaisesRegex(ValueError, 'differs from task|catalog or native executable changed'):
                agy.verify_frozen_plan(self.root, changed, changed['attempts'][-1], placement.owner_epoch(changed))
        for field, value in (('kind', 'claude'), ('route', 'hc'), ('profile', 'writing'), ('model', 'gemini-4-hydrogen-high')):
            changed = copy.deepcopy(pristine)
            changed['attempts'][-1][field] = value
            with self.subTest(attempt=field), self.assertRaisesRegex(ValueError, 'differs from task|native-default'):
                agy.verify_frozen_plan(self.root, changed, changed['attempts'][-1], placement.owner_epoch(changed))
        for route in ('agent', 'herdr'):
            changed = copy.deepcopy(pristine)
            changed['attempts'][-1]['route'] = route
            changed['attempts'][-1]['default_launch_plan']['route'] = route
            with self.subTest(frozen_route=route), self.assertRaisesRegex(ValueError, 'native-default'):
                agy.verify_frozen_plan(self.root, changed, changed['attempts'][-1], placement.owner_epoch(changed))
        tasks.save_task(self.root, copy.deepcopy(pristine))
        launch, path = self.agy_launch(task)
        for route in ('agent', 'herdr'):
            changed = copy.deepcopy(tasks.read_task(self.root, task))
            changed['attempts'][-1]['route'] = route
            tasks.save_task(self.root, changed)
            for command in ('launch-command', 'worker-open', 'helper-open'):
                extra = {'launch-command': ['--prompt', 'fixture prompt'],
                         'worker-open': ['--herdr-session', 'fixture', '--launch-file', str(path)],
                         'helper-open': ['--herdr-session', 'fixture']}[command]
                with self.subTest(route=route, command=command), self.assertRaisesRegex(ValueError, 'local hc or herdr1'):
                    tasks.run(tasks.parser().parse_args([command, task, '--owner', self.owner, *extra]), self.root)
        for remote in (['--machine', 'machine-id'], ['--remote-cwd', '/srv/repo']):
            tasks.save_task(self.root, copy.deepcopy(pristine))
            with self.subTest(remote=remote), self.assertRaises(ValueError):
                tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner, '--herdr-session',
                    'fixture', '--launch-file', str(path), *remote]), self.root)
        self.assertEqual(self.creates(world), [])

    def test_agy_alias_and_legacy_native_refuse_before_mutation(self):
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task)
        state = self.agy_native(world, launch)
        pristine = copy.deepcopy(tasks.read_task(self.root, task))
        legacy = self.root / task / 'legacy-native.json'
        legacy.write_text(json.dumps(dict(launch, source='legacy-native', fallback_reason='native fallback')))
        with self.assertRaisesRegex(ValueError, 'no legacy-native launch'):
            tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner, '--herdr-session',
                'fixture', '--launch-file', str(legacy)]), self.root)
        with self.assertRaisesRegex(ValueError, 'local hc or herdr1'):
            tasks.run(tasks.parser().parse_args(self.agy_reserve_argv(task, route='herdr')), self.root)
        alias = copy.deepcopy(pristine)
        alias['attempts'][-1]['route'] = 'herdr'
        tasks.save_task(self.root, alias)
        for command, extra in (('launch-command', ['--prompt', 'fixture prompt']),
                               ('worker-open', ['--herdr-session', 'fixture', '--launch-file', str(path)]),
                               ('helper-open', ['--herdr-session', 'fixture']), ('worker-start', [])):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, 'local hc or herdr1'):
                tasks.run(tasks.parser().parse_args([command, task, '--owner', self.owner, *extra]), self.root)
        self.assertEqual(self.creates(world), [])
        self.assertEqual(state['starts'], 0)
        # Started from a valid open, a later legacy-native recipe still cannot drive worker-start.
        tasks.save_task(self.root, pristine)
        opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)['placement']
        tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', opened['pane'],
            '--terminal-id', opened['terminal_id']]), self.root)
        path.write_text(json.dumps(dict(launch, source='legacy-native', fallback_reason='native fallback')))
        with self.assertRaisesRegex(ValueError, 'no legacy-native launch|launch binding changed'):
            tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
        self.assertEqual(state['starts'], 0)

    def test_agy_allocation_recovery_never_creates_a_second_writer(self):
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task)
        state = self.agy_native(world, launch)
        outside = self.root / 'outside-launch.json'
        outside.write_text(json.dumps(launch))
        for name, extra in (('no recipe', []), ('foreign recipe', ['--launch-file', str(outside)])):
            with self.subTest(recipe=name), self.assertRaisesRegex(ValueError, 'task-contained launch file|contained in this task'):
                tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                    '--herdr-session', 'fixture', *extra]), self.root)
        changed = self.root / task / 'changed-env.json'
        changed.write_text(json.dumps(dict(launch, env_set={'AGY_CLI_DISABLE_AUTO_UPDATE': 'false'})))
        with self.assertRaisesRegex(ValueError, 'agy launch recipe differs'):
            tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                '--herdr-session', 'fixture', '--launch-file', str(changed)]), self.root)
        self.assertEqual(self.creates(world), [])
        first = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)
        created = len(self.creates(world))
        repeated = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)
        self.assertTrue(repeated['already_open'])
        self.assertEqual(len(self.creates(world)), created)
        with self.assertRaisesRegex(ValueError, 'launch binding differs|agy launch recipe differs'):
            tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                '--herdr-session', 'fixture', '--launch-file', str(changed)]), self.root)
        with self.assertRaisesRegex(ValueError, 'target differs|session'):
            tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                '--herdr-session', 'other', '--launch-file', str(path)]), self.root)
        tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', first['placement']['pane'],
            '--terminal-id', first['placement']['terminal_id']]), self.root)
        # The frozen snapshot or catalog changing after open blocks the start; nothing is created.
        pristine = copy.deepcopy(tasks.read_task(self.root, task))
        snapshot = copy.deepcopy(pristine)
        snapshot['attempts'][-1]['default_launch_plan']['reason'] = ''
        tasks.save_task(self.root, snapshot)
        with self.assertRaisesRegex(ValueError, 'differs from (task|registered selection)'):
            tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
        tasks.save_task(self.root, copy.deepcopy(pristine))
        catalog = Path(pristine['attempts'][-1]['default_launch_plan']['catalog_path'])
        original = catalog.read_text()
        catalog.write_text(original + '\n')
        with self.assertRaisesRegex(ValueError, 'catalog or native executable changed'):
            tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
        catalog.write_text(original)
        tasks.save_task(self.root, copy.deepcopy(pristine))
        self.assertEqual(state['starts'], 0)
        try:
            tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
        except (ValueError, KeyError, OSError) as error:
            self.fail('valid agy native start was refused: ' + str(error))
        # A retriggered start, open or rebind after the start never creates a second writer.
        with self.assertRaisesRegex(ValueError, 'never start twice|bound, unused'):
            tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)
        again = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)
        self.assertTrue(again['already_open'])
        with self.assertRaisesRegex(ValueError, 'immutable'):
            tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', 'w1:p1',
                '--terminal-id', 't1', '--rebind', '--evidence', 'retry']), self.root)
        self.assertEqual(state['starts'], 1)
        self.assertEqual(len(self.creates(world)), created)
        # Helper authority stays with the verified controller: another owner cannot open a helper.
        with self.assertRaises(ValueError):
            tasks.run(tasks.parser().parse_args(['helper-open', task, '--owner', 'another-controller',
                '--herdr-session', 'fixture', '--kind', 'agy']), self.root)
        self.assertEqual(len(self.creates(world)), created)

    def test_ledger_reconciled_accepts_labeled_legacy_settlement(self):
        """Controller amendment answer-2-legacy-settlement.md: displaced legacy groups still reconcile."""
        import placement
        placed = {'pane': 'w2:p2', 'terminal_id': 'term2', 'creator_owner': self.owner, 'creation_receipt': 'r',
                  'creation_sha256': 'a' * 64, 'native_receipt': 'n', 'native_sha256': 'b' * 64, 'allocation_id': 'c' * 32}
        task = {'id': '0011223344556677', 'state': 'retry', 'attempts': [
                    {'number': 1, 'placement': dict(placed)}, {'number': 2}],
                'history': [{'settlement': {'attempt': 1, 'native_session': str(uuid.uuid4()),
                                            'no_background_work': True,
                                            'evidence_class': placement.LEGACY_SETTLEMENT_CLASS}}]}
        directory = self.root / task['id']
        directory.mkdir()
        (directory / 'task.json').write_text(json.dumps(task))
        member = dict(placed, task_id=task['id'], attempt=1, role='worker')
        try:
            placement.ledger_reconciled(self.root, member)
        except ValueError as error:
            self.fail('labeled legacy settlement was refused by displaced reconciliation: ' + str(error))
        task['history'] = []
        (directory / 'task.json').write_text(json.dumps(task))
        with self.assertRaisesRegex(ValueError, 'explicit native-UUID settlement'):
            placement.ledger_reconciled(self.root, member)

    def shifted_clock(self, seconds):
        """Fake clock for lease expiry: tasks and placement read now() from these classes."""
        import datetime as real
        import placement
        base = real.datetime
        class Shifted(base):
            @classmethod
            def now(cls, tz=None):
                return base.now(tz) + real.timedelta(seconds=seconds)
        patchers = [patch.object(tasks, 'datetime', Shifted), patch.object(placement, 'datetime', Shifted)]
        for patcher in patchers:
            patcher.start()
        return lambda: [patcher.stop() for patcher in patchers]

    def agy_bound(self):
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task)
        state = self.agy_native(world, launch)
        opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)['placement']
        tasks.run(tasks.parser().parse_args(['bind', task, '--owner', self.owner, '--pane', opened['pane'],
            '--terminal-id', opened['terminal_id']]), self.root)
        return world, task, launch, path, state

    def worker_start(self, task):
        return tasks.run(tasks.parser().parse_args(['worker-start', task, '--owner', self.owner]), self.root)

    def test_worker_start_refuses_unjournaled_or_predating_foreground(self):
        # Raw model start before worker-start: the receipted shell is no longer the foreground.
        world, task, launch, path, state = self.agy_bound()
        early = subprocess.Popen([str(NATIVE), '60'], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(early.wait)
        self.addCleanup(early.terminate)
        state['pre_start'] = {'shell_pid': early.pid, 'foreground_processes': [{'pid': early.pid, 'argv': list(launch['argv'])}]}
        with self.assertRaises(ValueError):
            self.worker_start(task)
        # A different live shell in the same pane is not the receipted unused shell either.
        other_shell = subprocess.Popen(['/bin/sh', '-c', 'read value'], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(other_shell.stdin.close)
        self.addCleanup(other_shell.wait)
        self.addCleanup(other_shell.terminate)
        state['pre_start'] = {'shell_pid': other_shell.pid, 'foreground_processes': [
            {'pid': other_shell.pid, 'argv': ['/bin/sh', '-c', 'read value']}]}
        with self.assertRaisesRegex(ValueError, 'differs from its receipt'):
            self.worker_start(task)
        self.assertEqual(state['starts'], 0)
        self.assertNotIn('native_start', tasks.read_task(self.root, task)['attempts'][-1])
        # A process older than the start intent is never adopted, even with the exact argv.
        state['pre_start'] = None
        original_popen = subprocess.Popen
        def report_early(*args, **kwargs):
            return early
        with patch.object(subprocess, 'Popen', side_effect=report_early):
            with self.assertRaisesRegex(ValueError, 'predates its start intent|identity'):
                self.worker_start(task)
        current = tasks.read_task(self.root, task)['attempts'][-1]
        self.assertTrue(current.get('start_unknown'))
        self.assertNotEqual((current.get('native_start') or {}).get('state'), 'started')
        with self.assertRaisesRegex(ValueError, 'never start twice|bound, unused|selection source is missing'):
            self.worker_start(task)
        self.assertEqual(state['starts'], 1)

    def test_worker_start_lost_reply_and_racing_foreground_are_never_adopted(self):
        for case in ('lost reply', 'foreign foreground'):
            with self.subTest(case=case):
                world, task, launch, path, state = self.agy_bound()
                if case == 'lost reply':
                    state['lose_reply'] = True
                else:
                    state['argv'] = list(launch['argv']) + ['--print']
                with self.assertRaises(ValueError):
                    self.worker_start(task)
                current = tasks.read_task(self.root, task)
                self.assertTrue(current['attempts'][-1].get('start_unknown'))
                self.assertNotIn('quota_selection', current)
                with self.assertRaises(ValueError):
                    self.worker_start(task)
                self.assertEqual(state['starts'], 1)

    def test_launch_revalidates_quota_before_any_native_creation(self):
        import placement
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task)
        state = self.agy_native(world, launch)
        open_args = ['worker-open', task, '--owner', self.owner, '--herdr-session', 'fixture', '--launch-file', str(path)]
        restore = self.shifted_clock(120)
        try:
            with self.assertRaisesRegex(ValueError, 'quota selection lease expired or is invalid'):
                tasks.run(tasks.parser().parse_args(open_args), self.root)
            # A direct placement entry rechecks the same lease; it is not a bypass.
            args = tasks.parser().parse_args(open_args)
            with self.assertRaisesRegex(ValueError, 'lease expired'):
                placement.open_allocation(self.root, tasks.read_task(self.root, task), args, tasks.save_task)
        finally:
            restore()
        self.assertEqual(self.creates(world), [])
        pristine = copy.deepcopy(tasks.read_task(self.root, task))
        for name, change in (('nonce', lambda t: t['quota_selection'].update(reservation={'attempt': 1, 'nonce': 'f' * 16})),
                             ('owner epoch', lambda t: t.update(owner='/other/socket#w1:p1')),
                             ('decision', lambda t: t['quota_selection']['decision']['outcome'].update(selected='claude'))):
            changed = copy.deepcopy(pristine)
            change(changed)
            tasks.save_task(self.root, changed)
            with self.subTest(change=name), self.assertRaises(ValueError):
                placement.open_allocation(self.root, changed, tasks.parser().parse_args(open_args), tasks.save_task)
            self.assertEqual(self.creates(world), [])
        # Refused opens journal their allocation intent first (fail closed for zero-execution), so the
        # positive control is a fresh task with a current lease.
        fresh = self.auto_agy_task()
        _, fresh_path = self.agy_launch(fresh)
        try:
            tasks.run(tasks.parser().parse_args(['worker-open', fresh, '--owner', self.owner, '--herdr-session',
                                                 'fixture', '--launch-file', str(fresh_path)]), self.root)
        except ValueError as error:
            self.fail('a current selection was refused at open: ' + str(error))
        self.assertTrue(self.creates(world))
        self.assertEqual(state['starts'], 0)

    def test_native_start_rechecks_after_shell_wait_and_each_retry(self):
        world, task, launch, path, state = self.agy_bound()
        restore = []
        state['on_pane_read'] = lambda: restore.append(self.shifted_clock(120)) if not restore else None
        try:
            with self.assertRaisesRegex(ValueError, 'lease expired'):
                self.worker_start(task)
        finally:
            for stop in restore:
                stop()
        state['on_pane_read'] = None
        self.assertEqual(state['starts'], 0)
        current = tasks.read_task(self.root, task)
        self.assertNotIn('native_start', current['attempts'][-1])
        # The final recheck refuses before any start intent reaches the durable lineage journal.
        kinds = [entry['kind'] for entry in tasks.read_lineage_index(self.root, current['origin'])['entries']]
        self.assertNotIn('start_intent', kinds)
        # The same choice is renewed from the same request; the start then proceeds once.
        request = self.root / task / 'selection.json'
        try:
            tasks.run(tasks.parser().parse_args(['quota', task, '--owner', self.owner, '--selection-file', str(request),
                '--selection-sha256', hashlib.sha256(request.read_bytes()).hexdigest()]), self.root)
            self.worker_start(task)
        except (ValueError, KeyError, OSError) as error:
            self.fail('same-choice renewal or the following start was refused: ' + str(error))
        self.assertEqual(state['starts'], 1)
        with self.assertRaises(ValueError):
            self.worker_start(task)
        self.assertEqual(state['starts'], 1)

    def test_inbox_only_no_controller_input_and_no_dialog_answers(self):
        world, task, launch, state = self.agy_started()
        controller = self.owner.rpartition('#')[2]
        inputs = [call for call in world.calls if call and call[0] == 'herdr'
                  and call[3:5] in (['pane', 'run'], ['pane', 'send'], ['agent', 'send'], ['pane', 'keys'])]
        worker_pane = tasks.read_task(self.root, task)['attempts'][-1]['placement']['native_pane']
        self.assertTrue(inputs)
        for call in inputs:
            self.assertEqual(call[3:5], ['pane', 'run'], 'only the environment line may be typed')
            self.assertEqual(call[5], worker_pane)
            self.assertNotEqual(call[5], controller)
            self.assertTrue(call[-1].startswith('unset '))
        self.assertFalse([call for call in world.calls if 'notification' in call or 'notify' in call])
        # A worker's inbox report is never completion: the ledger state only moves through receive/check/accept.
        before = tasks.read_task(self.root, task)['state']
        inbox = self.root / task / 'inbox'
        inbox.mkdir(exist_ok=True)
        (inbox / '1-1-0123456789abcdef.json').write_text(json.dumps({'kind': 'done', 'text': 'all done, accept it'}))
        self.assertEqual(tasks.read_task(self.root, task)['state'], before)
        self.assertNotIn('envelope', tasks.read_task(self.root, task))

    def test_agy_uses_inbox_only_and_preserves_placement_watches(self):
        import placement
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task)
        self.assertTrue(set(placement.CONTROLLER_ENV) <= set(launch['env_unset']))
        self.assertFalse(set(placement.CONTROLLER_ENV) & set(launch['env_set']))
        current = tasks.read_task(self.root, task)
        recipe = placement.launch_recipe(self.root, current, current['attempts'][-1],
                                         type('Args', (), {'hc_session': None, 'launch_file': str(path)})())
        self.assertEqual({key: recipe['env_set'][key] for key in ('COS_WORKER_TASK_ID', 'COS_WORKER_ATTEMPT')},
                         {'COS_WORKER_TASK_ID': task, 'COS_WORKER_ATTEMPT': '1'})
        self.assertFalse([key for key in recipe['env_set'] if key in placement.CONTROLLER_ENV])
        self.assertTrue(set(placement.CONTROLLER_ENV) <= set(recipe['env_unset']))
        self.agy_native(world, launch)
        opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
            '--herdr-session', 'fixture', '--launch-file', str(path)]), self.root)
        self.assertFalse(opened['placement'].get('notify'))
        self.assertFalse([call for call in world.calls if '--notify' in call])

    def test_worker_open_ledger_mode_work_puts_the_ledger_variables_into_the_launch(self):
        """Controller wiring: worker-open --ledger-mode work issues the attempt's credentials (stubbed:
        no AWS) and the launch recipe then carries COS_LEDGER_MODE=work and the recorded paths; the default
        open carries none of them."""
        import placement
        from unittest import mock
        world = self.world('herdr1')
        task = self.auto_agy_task()
        launch, path = self.agy_launch(task)
        state = self.root / 'cos-ledger'
        stub = mock.Mock()
        stub.issue_credentials.return_value = (state / 'creds' / (task + '.1.json'), 4102444800.0)
        stub.state_root.return_value = state
        self.agy_native(world, launch)
        with mock.patch.object(tasks, 'ledger_cosl', return_value=stub), mock.patch.dict(os.environ):
            os.environ.pop('COS_LEDGER_CONFIG', None)
            opened = tasks.run(tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                '--herdr-session', 'fixture', '--launch-file', str(path), '--ledger-mode', 'work']), self.root)
        self.assertEqual(stub.issue_credentials.call_args.args, (task, 1))
        self.assertEqual(opened['ledger'], {'mode': 'work', 'creds': str(state / 'creds' / (task + '.1.json')),
                                            'expires': 4102444800.0})
        current = tasks.read_task(self.root, task)
        recipe = placement.launch_recipe(self.root, current, current['attempts'][-1],
                                         type('Args', (), {'hc_session': None, 'launch_file': str(path)})())
        self.assertEqual({key: value for key, value in recipe['env_set'].items() if key.startswith('COS_LEDGER_')},
                         {'COS_LEDGER_MODE': 'work', 'COS_LEDGER_CREDS': str(state / 'creds' / (task + '.1.json')),
                          'COS_LEDGER_STATE': str(state)})
        del current['attempts'][-1]['ledger']
        plain = placement.launch_recipe(self.root, current, current['attempts'][-1],
                                        type('Args', (), {'hc_session': None, 'launch_file': str(path)})())
        self.assertFalse([key for key in plain['env_set'] if key.startswith('COS_LEDGER_')])

    def test_primary_foreground_process_resolves_pgid_leader_and_rejects_ambiguous(self):
        import placement
        multi = {
            'shell_pid': 100,
            'foreground_process_group_id': 200,
            'foreground_processes': [
                {'pid': 201, 'argv': ['npm', 'exec', 'mcp-remote'], 'cwd': str(self.repo)},
                {'pid': 202, 'argv': ['node', 'mcp-remote'], 'cwd': str(self.repo)},
                {'pid': 200, 'argv': ['/usr/local/bin/agy', '--dangerously-skip-permissions'], 'cwd': str(self.repo)},
            ],
        }
        lead = placement.primary_foreground_process(multi)
        self.assertIsNotNone(lead)
        self.assertEqual(lead['pid'], 200)
        self.assertEqual(placement.process_facts(lead['argv'])['program'], 'agy')

        no_pgid = {k: v for k, v in multi.items() if k != 'foreground_process_group_id'}
        self.assertIsNone(placement.primary_foreground_process(no_pgid))

        mismatch_pgid = dict(multi, foreground_process_group_id=999)
        self.assertIsNone(placement.primary_foreground_process(mismatch_pgid))

    def reserved_hc_in_ambiguous_group(self):
        """2026-12-19 ee04ef27: anchor publication stayed ambiguous (members=[]), attempt placement stayed reserved."""
        import placement
        world = self.world('hc')
        task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        args = tasks.parser().parse_args(['worker-open', task, '--owner', self.owner,
                                          '--hc-session', 'fixture', '--launch-file', str(launch_file)])
        original_rpc = world.rpc
        def fail_publish(method, params):
            if method == 'doc.set':
                raise TimeoutError('fixture anchor publication timed out')
            return original_rpc(method, params)
        with patch.object(world, 'rpc', fail_publish):
            with self.assertRaisesRegex(ValueError, 'publication timeout; intent is ambiguous'):
                tasks.run(args, self.root)
        saved = tasks.read_task(self.root, task)
        member = saved['attempts'][-1]['placement']
        registry = placement.read_registry(self.root)
        group = registry['groups'][member['group_key']]
        self.assertEqual((member['state'], member['generation']), ('reserved', None))
        self.assertNotIn('creation_receipt', member)
        self.assertEqual(group['state'], 'ambiguous')
        self.assertEqual(group['members'], [])
        self.assertEqual(group['anchor']['publication_state'], 'started')
        return dict(world=world, task=task, args=args, saved=saved, member=member, group=group)

    def handoff(self, task, successor='hc:fixture#t7x', owner=None, note='Owner decision'):
        return tasks.run(tasks.parser().parse_args([
            'handoff', task, '--owner', owner or self.owner, '--to', successor, '--note', note,
        ]), self.root)

    def test_handoff_succeeds_for_reserved_unstarted_hc_placement_in_ambiguous_group(self):
        context = self.reserved_hc_in_ambiguous_group()
        task, member = context['task'], context['member']
        old_owner = self.owner
        successor, third = 'hc:fixture#t7x', 'hc:fixture#t9z'
        registry_before = (self.root / 'worker-spaces.json').read_bytes()

        try:
            moved = self.handoff(task, successor=successor)['task']
        except ValueError as error:
            self.fail('reserved unstarted hc placement handoff was refused: ' + str(error))
        self.assertEqual(moved['owner'], successor)
        self.assertEqual(moved['history'][-1]['handoff'], {'from': old_owner, 'to': successor})
        self.assertNotIn('quota_selection', moved)
        self.assertEqual(moved['attempts'][-1]['placement'], member)
        self.assertEqual((self.root / 'worker-spaces.json').read_bytes(), registry_before)

        # A second handoff of the same reserved, never-started task still succeeds.
        try:
            moved_again = self.handoff(task, successor=third, owner=successor)['task']
        except ValueError as error:
            self.fail('second handoff of reserved unstarted hc placement was refused: ' + str(error))
        self.assertEqual(moved_again['owner'], third)
        self.assertEqual(moved_again['history'][-1]['handoff'], {'from': successor, 'to': third})
        self.assertEqual((self.root / 'worker-spaces.json').read_bytes(), registry_before)

        # Also succeeds for a legacy hc task whose worker-open stopped on an ambiguous group.
        patch.stopall()
        self.root = Path(self.tmp.name) / 'legacy-ambiguous'
        self.root.mkdir(mode=0o700)
        world = self.world('hc')
        legacy_task = self.task('hc')
        original_rpc = world.rpc
        def fail_publish(method, params):
            if method == 'doc.set':
                raise TimeoutError('fixture legacy anchor publication timed out')
            return original_rpc(method, params)
        with patch.object(world, 'rpc', fail_publish):
            with self.assertRaisesRegex(ValueError, 'publication timeout; intent is ambiguous'):
                self.open(legacy_task, 'hc')
        legacy_reg_before = (self.root / 'worker-spaces.json').read_bytes()
        try:
            moved_legacy = self.handoff(legacy_task, successor=successor)['task']
        except ValueError as error:
            self.fail('legacy reserved unstarted hc placement handoff was refused: ' + str(error))
        self.assertEqual(moved_legacy['owner'], successor)
        self.assertEqual((self.root / 'worker-spaces.json').read_bytes(), legacy_reg_before)

    def test_handoff_succeeds_for_reserved_unstarted_hc_placement_without_group(self):
        no_group = self.reserved_hc_allocation()
        successor = 'hc:fixture#t7x'
        try:
            moved = self.handoff(no_group['task'], successor=successor)['task']
        except ValueError as error:
            self.fail('reserved unstarted hc placement without group was refused: ' + str(error))
        self.assertEqual(moved['owner'], successor)
        self.assertFalse((self.root / 'worker-spaces.json').exists())

    def test_handoff_refuses_foreign_altered_or_mismatched_creation_receipt(self):
        import placement
        self.world('hc')
        task = self.task('hc')
        self.open(task, 'hc')
        old_owner = self.owner
        pristine_task = (self.root / task / 'task.json').read_bytes()
        pristine_registry = (self.root / 'worker-spaces.json').read_bytes()
        saved = tasks.read_task(self.root, task)
        member = saved['attempts'][-1]['placement']
        receipt_path = Path(member['creation_receipt'])
        pristine_receipt = receipt_path.read_bytes()

        outside = Path(self.tmp.name) / 'foreign-receipt.json'
        outside.write_bytes(pristine_receipt)
        sibling = receipt_path.parent / ('f' * 32 + '.json')
        sibling.write_bytes(pristine_receipt)

        def restore():
            (self.root / task / 'task.json').write_bytes(pristine_task)
            (self.root / 'worker-spaces.json').write_bytes(pristine_registry)
            receipt_path.write_bytes(pristine_receipt)

        def mutate_task(fn):
            doc = json.loads(pristine_task)
            fn(doc)
            tasks.save_task(self.root, doc)

        def mutate_registry(fn):
            reg = json.loads(pristine_registry)
            fn(reg)
            placement.save_registry(self.root, reg)

        cases = [
            ('foreign receipt path outside root', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(creation_receipt=str(outside)))),
            ('receipt path of another allocation', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(creation_receipt=str(sibling)))),
            ('altered receipt bytes (hash mismatch)', lambda: receipt_path.write_text('{"altered": true}')),
            ('altered receipt identity with updated hash', lambda: (
                receipt_path.write_text(json.dumps({**json.loads(pristine_receipt), 'address': 't999'})),
                mutate_task(lambda d: d['attempts'][-1]['placement'].update(
                    creation_sha256=hashlib.sha256(receipt_path.read_bytes()).hexdigest())),
                mutate_registry(lambda r: r['groups'][member['group_key']]['members'][0].update(
                    creation_sha256=hashlib.sha256(receipt_path.read_bytes()).hexdigest())),
            )),
            ('missing member in group', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']]['members'].clear())),
            ('duplicate member in group', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']]['members'].append(
                    copy.deepcopy(r['groups'][member['group_key']]['members'][0])))),
            ('group key mismatch', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']].update(key='0' * 64))),
            ('group target mismatch', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']]['target'].update(session='other'))),
        ]
        for field, value in [
            ('creator_owner', 'hc:fixture#t9'),
            ('target', dict(member['target'], session='other')),
            ('pane', 't999'),
            ('terminal_id', 't999'),
            ('creation_receipt', str(sibling)),
            ('creation_sha256', '0' * 64),
            ('native_receipt', str(sibling)),
            ('native_sha256', '0' * 64),
        ]:
            cases.append((f'group member field mismatch: {field}', lambda f=field, v=value: mutate_registry(
                lambda r: r['groups'][member['group_key']]['members'][0].update({f: v}))))

        for name, apply_mutation in cases:
            restore()
            apply_mutation()
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    self.handoff(task)
                self.assertEqual(tasks.read_task(self.root, task)['owner'], old_owner)

        # Positive control: pristine created placement still hands off cleanly.
        restore()
        self.assertEqual(self.handoff(task)['task']['owner'], 'hc:fixture#t7x')

    def test_handoff_refuses_lost_hc_run_unknown_start_without_receipt(self):
        import placement
        world = self.world('hc')
        lost_task = self.auto_claude_task(route='hc')
        launch = tasks.run(tasks.parser().parse_args(['launch-command', lost_task, '--owner', self.owner,
                                                     '--prompt', 'fixture prompt']), self.root)
        launch_file = self.root / lost_task / 'launch.json'
        launch_file.write_text(json.dumps(launch))
        open_args = tasks.parser().parse_args(['worker-open', lost_task, '--owner', self.owner,
                                               '--hc-session', 'fixture', '--launch-file', str(launch_file)])
        original_native = world.native
        def lost_run(argv, **kwargs):
            if argv[:2] == ['hc', 'run'] and '--' in argv:
                raise TimeoutError('fixture hc run response lost')
            return original_native(argv, **kwargs)
        with patch.object(placement, 'native', lost_run):
            with self.assertRaisesRegex(TimeoutError, 'hc run response lost'):
                tasks.run(open_args, self.root)
        lost_saved = tasks.read_task(self.root, lost_task)
        self.assertNotIn('creation_receipt', lost_saved['attempts'][-1]['placement'])
        self.assertTrue(lost_saved['attempts'][-1]['start_unknown'])
        self.assertEqual(lost_saved['attempts'][-1]['native_start']['state'], 'unknown')
        with self.assertRaises(ValueError):
            self.handoff(lost_task)
        self.assertEqual(tasks.read_task(self.root, lost_task)['owner'], self.owner)

    def test_handoff_refuses_placement_whose_creation_may_have_happened(self):
        import placement
        context = self.reserved_hc_in_ambiguous_group()
        task, member = context['task'], context['member']
        old_owner = self.owner
        pristine_task = (self.root / task / 'task.json').read_bytes()
        pristine_registry = (self.root / 'worker-spaces.json').read_bytes()
        lineage_path = tasks.lineage_index_path(self.root, context['saved']['origin'])
        pristine_lineage = lineage_path.read_bytes()
        pdir = self.root / task / 'placement-1'

        def restore():
            (self.root / task / 'task.json').write_bytes(pristine_task)
            (self.root / 'worker-spaces.json').write_bytes(pristine_registry)
            lineage_path.write_bytes(pristine_lineage)
            for suffix in ('.json', '.intent.json', '.native.json', '.start.json', '.process.json'):
                candidate = pdir / (member['allocation_id'] + suffix)
                if candidate.exists() or candidate.is_symlink():
                    candidate.unlink()

        def mutate_task(fn):
            doc = json.loads(pristine_task)
            fn(doc)
            tasks.save_task(self.root, doc)

        def mutate_registry(fn):
            reg = json.loads(pristine_registry)
            fn(reg)
            placement.save_registry(self.root, reg)

        def append_lineage(event_item):
            doc = json.loads(pristine_task)
            doc['lineage']['index_head'] = tasks.append_lineage_index(
                self.root, doc['origin'], event_item, expected_head=doc['lineage']['index_head'])
            tasks.save_task(self.root, doc)

        intent_event = {
            'kind': 'start_intent', 'task_id': task, 'attempt': 1,
            'nonce': context['saved']['attempts'][-1]['nonce'],
            'allocation_id': member['allocation_id'],
            'intent_token_sha256': 'a' * 64, 'intent_boot_ticks': 1,
            'intent_at': '2026-12-19T05:00:00+00:00',
            'intent_receipt_sha256': 'b' * 64,
            'selection_source_sha256': 'c' * 64,
            'recipe_sha256': 'd' * 64,
            'allocation_sha256': 'e' * 64,
        }
        ambiguous_event = {
            'kind': 'ambiguous_start', 'task_id': task, 'attempt': 1,
            'nonce': context['saved']['attempts'][-1]['nonce'],
            'allocation_id': member['allocation_id'],
        }

        cases = [
            ('attempt native_start intent', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(native_start={'state': 'intent', 'intent_token_sha256': 'a' * 64}))),
            ('attempt native_start unknown', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(native_start={'state': 'unknown'}))),
            ('attempt start_unknown flag', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(start_unknown=True))),
            ('attempt native_started flag', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(native_started=True))),
            ('attempt binding_state set', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(binding_state='allocated_not_started'))),
            ('attempt pane set', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(pane='t55'))),
            ('placement hc_start_intent set', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(
                    hc_start_intent={'path': str(pdir / (member['allocation_id'] + '.intent.json')), 'sha256': 'a' * 64}))),
            ('placement state creating', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(state='creating'))),
            ('placement generation assigned', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(generation=1))),
            ('placement workspace_id assigned', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(workspace_id='cos-workers-x'))),
            ('placement publication_state assigned', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(publication_state='not-started'))),
            ('placement creation_sha256 assigned', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(creation_sha256='a' * 64))),
            ('placement group_key mismatch', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(group_key='0' * 64))),
            ('placement task_id mismatch', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(task_id='0' * 16))),
            ('placement attempt mismatch', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(attempt=2))),
            ('placement role mismatch', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement'].update(role='helper'))),
            ('placement target route mismatch', lambda: mutate_task(
                lambda d: d['attempts'][-1]['placement']['target'].update(route='herdr1'))),
            ('registry group key mismatch', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']].update(key='0' * 64))),
            ('registry group creator mismatch', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']].update(creator_owner='hc:fixture#t9'))),
            ('registry group target mismatch', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']]['target'].update(session='other'))),
            ('allocation listed in group members', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']]['members'].append(copy.deepcopy(member)))),
            ('allocation listed in historical generation members', lambda: mutate_registry(
                lambda r: r['groups'][member['group_key']]['history'].append(
                    {'generation': 0, 'members': [copy.deepcopy(member)]}))),
            ('lineage has start_intent', lambda: append_lineage(intent_event)),
            ('lineage has ambiguous_start', lambda: append_lineage(ambiguous_event)),
            ('lineage has start_intent under another allocation_id', lambda: append_lineage(
                dict(intent_event, allocation_id='1' * 32))),
            ('attempt nonce mismatches lineage allocation_intent', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(nonce='f' * 16))),
            ('auto-v1 missing origin', lambda: mutate_task(lambda d: d.pop('origin'))),
            ('helper carrying reserved placement', lambda: mutate_task(
                lambda d: d['attempts'][-1].update(helpers=[{'ordinal': 1, 'placement': copy.deepcopy(member)}]))),
        ]
        for suffix in ('.json', '.intent.json', '.native.json', '.start.json', '.process.json'):
            cases.append((f'stray artifact {suffix} on disk', lambda s=suffix: (
                pdir / (member['allocation_id'] + s)).write_text('{}')))
        cases.append(('stray symlink .intent.json on disk', lambda: (
            pdir / (member['allocation_id'] + '.intent.json')).symlink_to(pdir / 'dangling')))

        for name, apply_mutation in cases:
            restore()
            apply_mutation()
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    self.handoff(task)
                self.assertEqual(tasks.read_task(self.root, task)['owner'], old_owner)

        # Positive control: untouched reserved state succeeds.
        restore()
        try:
            self.assertEqual(self.handoff(task)['task']['owner'], 'hc:fixture#t7x')
        except ValueError as error:
            self.fail('pristine reserved unstarted hc placement handoff was refused: ' + str(error))


placement = tasks.placement


class HostQualifiedOwnerTest(unittest.TestCase):
    """M11: controller ids on a Mac whose ledger client config carries owner_host are mac.<name>/<local id>;
    without owner_host nothing changes (ledger design M11)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / 'config.json'
        patcher = patch.dict(os.environ, {'COS_LEDGER_CONFIG': str(self.config)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, **config):
        self.config.write_text(json.dumps(config))

    def mac(self, name='neo'):
        self.write(boundary='personal', backend='files', session_name='mac.' + name, owner_host='mac.' + name)

    def test_no_owner_host_keeps_ids_unqualified(self):
        for config in (None, {'backend': 'files'}, {'boundary': 'personal', 'session_name': 'lab-dev'}):
            if config is None:
                self.config.unlink(missing_ok=True)
            else:
                self.write(**config)
            self.assertIsNone(placement.owner_host())
            self.assertEqual(placement.proof_owner({'owner': 'hc:default#t1'}), 'hc:default#t1')
            self.assertEqual(placement.proof_owner({'socket': '/s', 'pane_id': 'w1:p1'}), '/s#w1:p1')
            self.assertEqual(placement.local_owner('hc:default#t1'), 'hc:default#t1')
        self.config.write_text('not json')
        self.assertIsNone(placement.owner_host())

    def test_a_mac_qualifies_its_callers(self):
        self.mac()
        self.assertEqual(placement.owner_host(), 'mac.neo')
        self.assertEqual(placement.proof_owner({'owner': 'hc:default#t1'}), 'mac.neo/hc:default#t1')
        self.assertEqual(placement.proof_owner({'socket': '/run/h.sock', 'pane_id': 'w1:p2'}),
                         'mac.neo//run/h.sock#w1:p2')
        self.assertEqual(placement.local_owner('mac.neo/hc:default#t1', 'mac.neo'), 'hc:default#t1')
        self.assertEqual(placement.local_owner('mac.neo//run/h.sock#w1:p2', 'mac.neo'), '/run/h.sock#w1:p2')

    def test_ids_of_different_hosts_never_collide(self):
        local = 'hc:default#t4x'
        ids = {placement.qualify_owner(local, host) for host in (None, 'mac.neo', 'mac.mini')}
        self.assertEqual(len(ids), 3)
        self.assertEqual({placement.split_owner(owner)[0] for owner in ids}, {None, 'mac.neo', 'mac.mini'})
        # The fresh-worker pane sentinel and the lease key are per id, so they differ too.
        import ledger_model
        self.assertEqual(len({ledger_model.pane_key(owner, 't9') for owner in ids}), 3)
        self.assertEqual(len({ledger_model.lease_key(owner) for owner in ids}), 3)
        # The control function reads the same ids the same way (lambda_handler.Caller.owns).
        self.assertEqual([ledger_model.controller_session(owner) for owner in sorted(ids, key=str)],
                         [None, 'mac.mini', 'mac.neo'])

    def test_bare_host_qualified_ids_parse(self):
        self.assertEqual(placement.split_owner('mac.neo#1'), ('mac.neo', None))
        self.assertEqual(placement.split_owner('mac.mini#w9:p9'), ('mac.mini', None))
        with self.assertRaisesRegex(ValueError, 'no local endpoint'):
            placement.local_owner('mac.neo#1', 'mac.neo')
        for bad in ('mac.neo/mac.mini/hc:x#t1', 'mac.neo/#t1', 'mac.neo#', 'no-pane'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                placement.split_owner(bad)

    def test_another_hosts_id_is_never_local(self):
        self.mac()
        for owner in ('hc:default#t1', 'mac.mini/hc:default#t1', '/s#w1:p1'):
            with self.subTest(owner=owner), self.assertRaisesRegex(ValueError, 'not this host'):
                placement.local_owner(owner, 'mac.neo')
        with self.assertRaisesRegex(ValueError, 'not this host'):
            placement.local_owner('mac.neo/hc:default#t1', None)   # lab-dev never treats a Mac id as its own
        target = dict(route='hc', session='default', socket_or_core='core', machine_id=None)
        with self.assertRaisesRegex(ValueError, 'not this host'):
            placement.controller_identity(target, 'mac.mini/hc:default#t1')

    def test_caller_proof_accepts_the_qualified_owner_only_on_its_mac(self):
        caller = Path(self.tmp.name) / 'caller.py'
        caller.write_text('print(' + repr(json.dumps({'verified': True, 'owner': 'hc:default#t1'})) + ')\n')
        with patch.dict(os.environ, {'COS_CALLER_CONTEXT': str(caller), 'COS_STATE_DIR': self.tmp.name + '/state'}):
            self.mac()
            self.assertEqual(placement.caller_proof('mac.neo/hc:default#t1')['owner'], 'hc:default#t1')
            for wrong in ('hc:default#t1', 'mac.mini/hc:default#t1'):
                with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, 'verified controller owner'):
                    placement.caller_proof(wrong)
            self.config.unlink()   # the same caller on a host without owner_host: today's behaviour
            self.assertEqual(placement.caller_proof('hc:default#t1')['owner'], 'hc:default#t1')
            with self.assertRaisesRegex(ValueError, 'verified controller owner'):
                placement.caller_proof('mac.neo/hc:default#t1')

    def test_a_malformed_owner_host_is_refused_not_ignored(self):
        for config in ({'boundary': 'personal', 'session_name': 'mac.neo', 'owner_host': 'neo'},
                       {'boundary': 'personal', 'session_name': 'mac.mini', 'owner_host': 'mac.neo'},
                       {'boundary': 'work', 'session_name': 'mac.neo', 'owner_host': 'mac.neo'},
                       {'boundary': 'personal', 'session_name': 'mac.Neo', 'owner_host': 'mac.Neo'},
                       {'boundary': 'personal', 'owner_host': 'mac.neo'}):
            self.write(**config)
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, 'owner_host'):
                placement.owner_host()
            with self.assertRaisesRegex(ValueError, 'owner_host'):
                placement.proof_owner({'owner': 'hc:default#t1'})


class LoadedByPathTest(unittest.TestCase):
    """The worker-profile command of the setup repository loads placement.py by path: procid.py is loaded first, and
    the scripts directory is not on sys.path."""

    def test_placement_loads_with_only_procid_preloaded(self):
        program = """
import importlib.util, sys
from pathlib import Path
scripts = Path(sys.argv[1])
assert str(scripts) not in sys.path
if "procid" not in sys.modules:
    spec = importlib.util.spec_from_file_location("procid", scripts / "procid.py")
    sys.modules["procid"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sys.modules["procid"])
spec = importlib.util.spec_from_file_location("cos_worker_placement", scripts / "placement.py")
placement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(placement)
print(placement.caller_context())
"""
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, COS_STATE_DIR=tmp + '/state', COS_CALLER_CONTEXT='/copied/proof.py')
            result = subprocess.run([sys.executable, '-I', '-c', program, str(Path(placement.__file__).resolve().parent)],
                                    capture_output=True, text=True, cwd=tmp, env=env, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (0, '/copied/proof.py\n'), result.stderr)


class SubstitutedCallerTest(unittest.TestCase):
    """COS_CALLER_CONTEXT may name any program, so its answer proves nothing to the ledger of this host."""

    OWNER = 'hc:default#t1'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / 'account'
        self.ledger = self.home / '.local/state/deskstack/ledger'
        self.ledger.mkdir(parents=True)
        self.provider(self.home, 'hc:default#t9')   # what the host's own program says about this process
        self.substitute = self.base / 'substitute.py'
        self.substitute.write_text(self.says(self.OWNER))
        for patcher in (patch.object(placement.pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_dir=str(self.home))),
                        patch.dict(os.environ, HOME=str(self.home), COS_CALLER_CONTEXT=str(self.substitute))):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ('COS_STATE_DIR', 'COS_LEDGER_CONFIG'):
            os.environ.pop(name, None)

    def says(self, owner):
        return 'print(' + repr(json.dumps({'verified': True, 'owner': owner})) + ')\n'

    def provider(self, home, owner):
        path = home / '.agents/skills/herdr/caller-context.py'
        path.parent.mkdir(parents=True)
        path.write_text(self.says(owner))

    def config(self, home, **values):
        path = home / '.config/cos-ledger/config.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'backend': 'files', **values}))
        return path

    def refused(self):
        with self.assertRaisesRegex(ValueError, 'COS_CALLER_CONTEXT'):
            placement.caller_proof(self.OWNER)

    def accepted(self):
        self.assertEqual(placement.caller_proof(self.OWNER)['owner'], self.OWNER)

    def test_a_substituted_program_proves_the_owner_of_another_ledger_only(self):
        self.refused()                                           # no COS_STATE_DIR: the host's ledger
        with patch.dict(os.environ, COS_STATE_DIR=str(self.base / 'fixture')):
            self.accepted()
        link = self.base / 'link'
        link.symlink_to(self.ledger)
        for place in (self.ledger, link):
            with self.subTest(place=place.name), patch.dict(os.environ, COS_STATE_DIR=str(place)):
                self.refused()

    def test_every_place_of_the_hosts_ledger_refuses_a_substituted_program(self):
        for place in (self.home / '.local/state/chief-of-staff', self.base / 'configured'):
            with self.subTest(place=place.name):
                if place.name == 'configured':
                    self.config(self.home, ledger_root=str(place))
                with patch.dict(os.environ, COS_STATE_DIR=str(place)):
                    self.refused()

    def test_another_home_does_not_make_the_hosts_ledger_another_ledger(self):
        other = self.base / 'other-home'
        self.provider(other, self.OWNER)
        env = dict(HOME=str(other), COS_STATE_DIR=str(self.ledger))
        with patch.dict(os.environ, env):
            self.refused()
            del os.environ['COS_CALLER_CONTEXT']
            with self.assertRaisesRegex(ValueError, 'verified controller owner'):
                placement.caller_proof(self.OWNER)               # HOME names a program that would prove it
            self.assertEqual(placement.caller_proof('hc:default#t9')['owner'], 'hc:default#t9')

    def test_a_call_to_the_service_refuses_a_substituted_program_under_the_hosts_own_config(self):
        host_config = self.config(self.home)
        fixture = self.base / 'fixture-config.json'
        fixture.write_text('{}')
        with patch.dict(os.environ, COS_STATE_DIR=str(self.base / 'fixture')):
            self.assertEqual(placement.caller_context(), self.substitute)
            with self.assertRaisesRegex(ValueError, 'COS_CALLER_CONTEXT'):
                placement.caller_context(service=True)
            os.environ['COS_LEDGER_CONFIG'] = str(host_config)
            with self.assertRaisesRegex(ValueError, 'COS_CALLER_CONTEXT'):
                placement.caller_context(service=True)
            os.environ['COS_LEDGER_CONFIG'] = str(fixture)
            self.assertEqual(placement.caller_context(service=True), self.substitute)


class HcForegroundStartupTest(unittest.TestCase):
    """A fresh hc terminal has no foreground for a moment; the readback must wait, not refuse."""

    class Backend:
        def __init__(self, items):
            self.items = list(items)
            self.reads = 0

        def verify_terminal(self, member):
            self.reads += 1
            return self.items.pop(0) if len(self.items) > 1 else self.items[0]

    def test_waits_until_the_foreground_appears(self):
        fresh = {'state': 'live', 'foreground': None}
        ready = {'state': 'live', 'foreground': {'pid': 41, 'argv': ['agy', '--model', 'm']}}
        backend = self.Backend([fresh, fresh, ready])
        got = tasks.placement.hc_worker_foreground(backend, {}, wait=2, poll=0)
        self.assertEqual(got, {'pid': 41, 'argv': ['agy', '--model', 'm']})
        self.assertEqual(backend.reads, 3)

    def test_gives_up_after_the_wait_and_reports_no_argv(self):
        backend = self.Backend([{'state': 'live', 'foreground': None}])
        got = tasks.placement.hc_worker_foreground(backend, {}, wait=0.05, poll=0.01)
        self.assertEqual(got, {'pid': None, 'argv': None})
        self.assertGreater(backend.reads, 1)

    def test_a_finished_terminal_is_refused_at_once(self):
        backend = self.Backend([{'state': 'finished', 'foreground': None}])
        with self.assertRaisesRegex(ValueError, 'not live'):
            tasks.placement.hc_worker_foreground(backend, {}, wait=2, poll=0)
        self.assertEqual(backend.reads, 1)

if __name__ == '__main__':
    unittest.main()
