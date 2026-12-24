"""Quota policy ingress regressions; S3 extends these native adapters."""
import unittest
import uuid
import json
import hashlib
import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import io
import os
import socket
import shlex
import shutil
import subprocess
import sys
from unittest.mock import patch
import tempfile
import time
import types
from pathlib import Path
import tasks
import quota


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class CodexFrozenSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'codex'
        self.root = self.home / 'sessions' / '2026' / '01' / '01'
        self.root.mkdir(parents=True)
        self.nonce = '0123456789abcdef'
        self.prompt = 'Read brief | Attempt nonce: ' + self.nonce
        now = datetime.now(timezone.utc)
        self.start = (now - timedelta(seconds=2)).isoformat()
        self.deadline = (now + timedelta(seconds=2)).isoformat()

    def write(self, cwd='/work', prompt=None):
        session = str(uuid.uuid4())
        path = self.root / ('rollout-2026-01-01T00-00-00-' + session + '.jsonl')
        rows = [{'type': 'session_meta', 'payload': {'id': session, 'cwd': cwd}},
                {'type': 'event_msg', 'payload': {'type': 'item_completed', 'item':
                    {'type': 'UserMessage', 'content': [{'type': 'input_text', 'text': self.prompt if prompt is None else prompt}]}}}]
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        return path

    def identify(self, **overrides):
        options = dict(codex_home=self.home, cwd='/work', first_prompt=self.prompt, nonce=self.nonce,
                       started_at=self.start, deadline=self.deadline)
        options.update(overrides)
        return quota.codex_session_identity(**options)

    def test_unique_rollout_and_double_match(self):
        path = self.write()
        found = self.identify()
        self.assertEqual(found['path'], str(path))
        self.assertIn('not a native process-to-session receipt', found['evidence_class'])
        self.write()
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            self.identify()

    def test_wrong_cwd_and_missing_nonce_do_not_match(self):
        self.write(cwd='/elsewhere')
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            self.identify()
        with self.assertRaisesRegex(ValueError, 'nonce'):
            self.identify(first_prompt='Read brief')
        self.write(prompt='Read brief')
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            self.identify()

    def test_nonce_marker_is_accepted_only_at_its_exact_boundary(self):
        marker = 'Attempt nonce: ' + self.nonce
        accepted = {'one line': 'Read brief | ' + marker, 'legacy last line': 'Read brief\n' + marker,
                    'legacy middle line': 'Read brief\n' + marker + '\nand report'}
        for name, prompt in accepted.items():
            with self.subTest(name):
                path = self.write(cwd='/' + name.replace(' ', '-'), prompt=prompt)
                try:
                    found = self.identify(cwd='/' + name.replace(' ', '-'), first_prompt=prompt)
                except ValueError as error:
                    self.fail('a prompt that carries its nonce was refused: ' + str(error))
                self.assertEqual(found['path'], str(path))
        refused = {'text after the marker': 'Read brief | ' + marker + ' and report',
                   'a longer nonce': 'Read brief | ' + marker + '0', 'no separator': 'Read brief ' + marker,
                   'another nonce': 'Read brief | Attempt nonce: fedcba9876543210',
                   'one-line suffix on a multi-line prompt': 'Read brief\nnow | ' + marker,
                   'legacy line with other text': 'Read brief\nthe ' + marker}
        for name, prompt in refused.items():
            self.write(cwd='/refused', prompt=prompt)
            with self.subTest(name), self.assertRaisesRegex(ValueError, 'scope or nonce'):
                self.identify(cwd='/refused', first_prompt=prompt)
            with self.subTest(name + ', resumed'), self.assertRaisesRegex(ValueError, 'source or nonce'):
                quota.codex_resume_identity({}, '/work', self.prompt, prompt, self.nonce, self.start)

    def test_rollout_created_before_start_is_not_a_match(self):
        self.write()
        future = datetime.now(timezone.utc) + timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, 'exactly one'):
            self.identify(started_at=future.isoformat(), deadline=(future + timedelta(seconds=1)).isoformat())

    def test_resume_requires_bound_original_and_new_nonce_turn(self):
        path = self.write()
        previous = self.identify()
        nonce = 'fedcba9876543210'
        turn = 'Read next brief | Attempt nonce: ' + nonce
        started = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        def resume():
            return quota.codex_resume_identity(previous, '/work', self.prompt, turn, nonce, started)
        with self.assertRaisesRegex(ValueError, 'new turn'):
            resume()
        row = {'type': 'event_msg', 'timestamp': datetime.now(timezone.utc).isoformat(),
               'payload': {'type': 'item_completed', 'item': {'type': 'UserMessage',
                           'content': [{'type': 'input_text', 'text': turn}]}}}
        with path.open('a') as stream:
            stream.write(json.dumps(row) + '\n')
        self.assertEqual(resume()['session'], previous['session'])
        with self.assertRaisesRegex(ValueError, 'inode changed'):
            quota.codex_resume_identity({**previous, 'inode': 0}, '/work', self.prompt, turn, nonce, started)
        with self.assertRaisesRegex(ValueError, 'original session'):
            quota.codex_resume_identity(previous, '/work', 'other first prompt', turn, nonce, started)
        with self.assertRaisesRegex(ValueError, 'nonce'):
            quota.codex_resume_identity(previous, '/work', self.prompt, 'wrong', nonce, started)
        with self.assertRaisesRegex(ValueError, 'new turn'):
            quota.codex_resume_identity(previous, '/wrong', self.prompt, turn, nonce, started)


class ClaudeFrozenSessionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / 'config'
        self.cwd = '/fixture/project'
        self.session = str(uuid.uuid4())
        self.path = self.config / 'projects' / '-fixture-project' / (self.session + '.jsonl')
        self.path.parent.mkdir(parents=True)
        self.start = '2026-01-01T00:00:00+00:00'
        self.row = {'type': 'user', 'sessionId': self.session, 'cwd': self.cwd,
                    'timestamp': '2026-01-01T00:00:01+00:00', 'message': {'content': 'exact prompt'}}

    def write(self, *rows):
        self.path.write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def identify(self, **options):
        return quota.claude_session_identity(self.config, self.cwd, self.session,
                                             'exact prompt', self.start, **options)

    def test_fresh_and_resume_bind_the_derived_file(self):
        self.write(self.row)
        self.assertEqual(self.identify()['path'], str(self.path))
        self.assertEqual(self.identify(resume=True)['session'], self.session)

    def test_missing_file_and_mismatched_uuid_are_refused(self):
        with self.assertRaises(FileNotFoundError):
            self.identify()
        self.write({**self.row, 'sessionId': str(uuid.uuid4())}, self.row)
        with self.assertRaisesRegex(ValueError, 'session differs'):
            self.identify()

    def test_resume_needs_a_new_entry_and_exact_original_prompt(self):
        self.write({**self.row, 'timestamp': '2025-12-31T23:59:59+00:00'})
        with self.assertRaisesRegex(ValueError, 'does not prove'):
            self.identify(resume=True)
        self.write({**self.row, 'message': {'content': 'exact prompt '}})
        with self.assertRaisesRegex(ValueError, 'does not prove'):
            self.identify()

    def test_managed_observation_streams_without_the_legacy_file_cap(self):
        assistant = {'type': 'assistant', 'sessionId': self.session, 'cwd': self.cwd,
                     'timestamp': '2026-01-01T00:00:02+00:00', 'effort': 'high',
                     'message': {'model': 'opus'}}
        self.write(self.row, assistant)
        with patch.object(tasks, 'TRANSCRIPT_LIMIT', 5):
            with self.assertRaisesRegex(ValueError, 'too large'):
                tasks.claude_pairs(self.path, Path(self.cwd), datetime.fromisoformat(self.start), 'exact prompt')
            try:
                pairs, session = tasks.claude_pairs(self.path, Path(self.cwd), datetime.fromisoformat(self.start),
                                                    'exact prompt', stream=True)
            except ValueError as error:
                self.fail('managed stream was refused: ' + str(error))
        self.assertEqual(pairs, [('opus', 'high')])
        self.assertEqual(session, self.session)


def legacy_new_args(root, owner):
    """Create an inert, uniquely scoped controller receipt for existing fixtures."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    ident = uuid.uuid4().hex
    source = root / ('fixture-brief-' + ident + '.txt')
    source.write_text('synthetic fixture request: ' + ident)
    receipt = root / ('fixture-request-' + ident + '.json')
    value = {'schema': 'owner-request-v1', 'controller_owner': owner, 'request_key': ident,
             'action_id': ident, 'source_kind': 'controller-brief', 'source_path': str(source),
             'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(), 'source_locator': 'whole-file'}
    receipt.write_text(json.dumps(value))
    return ['--quota-policy', 'legacy', '--legacy-reason', 'synthetic fixture',
            '--owner-request-ref', str(receipt), '--action-id', ident, '--workspace-mode', 'no_repository']


def waive_skills_gate(args):
    """Fixtures that test other rules write no brief: waive the Skills gate (test_skills_gate.py tests it)."""
    gated = args[0] in {'launch-command', 'bind', 'receive'}
    return (*args, '--skills-waiver', 'synthetic fixture: no brief') if gated else tuple(args)


def owned_native_copy(target):
    """Copy `sleep` to target as a user-owned native executable that can run on this host.

    `copy`, not `copy2`: macOS refuses to copy the SIP flags of /bin/sleep (EPERM). On macOS
    the kernel kills a copied platform binary (SIGKILL at exec), so the copy is re-signed ad hoc.
    """
    shutil.copy(shutil.which('sleep'), target)
    os.chmod(target, 0o700)
    if sys.platform == 'darwin':
        subprocess.run(['codesign', '--force', '--sign', '-', str(target)], check=True, capture_output=True)


def skills_gate_off(case):
    """The same for a suite that calls tasks.run in process: for this test its tasks predate the gate.
    Not a mock patch, because test_worker_placement calls patch.stopall in the middle of a test."""
    case.addCleanup(setattr, tasks, 'SKILLS_GATE_SINCE', tasks.SKILLS_GATE_SINCE)
    tasks.SKILLS_GATE_SINCE = '9999-12-31T00:00:00+00:00'


def fixture_caller(directory, owner, route=None, **changes):
    """Write a caller-context stand-in proving `owner`; return its path for COS_CALLER_CONTEXT."""
    route = route or ('hc' if owner.startswith('hc:') else 'herdr1')
    proof = {'verified': True, 'owner': owner,
             **({'method': 'hc-foreground-ancestry', 'server': 'fixture'} if route == 'hc'
                else {'method': 'foreground-ancestry', 'session': 'fixture'}), **changes}
    path = Path(directory) / 'fixture-caller.py'
    path.write_text('print(' + repr(json.dumps(proof)) + ')\n')
    return str(path)


def fixture_agent_plan(directory, **changes):
    """Write a ready Claude plan for the Agent tool, which every agent attempt now requires."""
    path = Path(directory) / 'fixture-agent-plan.json'
    path.write_text(json.dumps({'route': 'agent', 'harness': 'claude', 'profile': 'dev', 'launch_ready': True, **changes}))
    return str(path)


AGY_LABELS = {'gemini-4-hydrogen-low': 'Gemini 4 Hydrogen (Low)', 'gemini-4-hydrogen-medium': 'Gemini 4 Hydrogen (Medium)',
              'gemini-4-hydrogen-high': 'Gemini 4 Hydrogen (High)', 'gemini-4-neon-high': 'Gemini 4 Neon (High)',
              'gemini-4-neon-xhigh': 'Gemini 4 Neon (XHigh)'}


def write_agy_catalog(path, executable, models, extra=()):
    """Write a saved native agy catalog listing `models` with their native labels; return its SHA-256."""
    rows = [{'id': name, 'label': AGY_LABELS[name]} for name in models] + list(extra)
    Path(path).write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
                                      'executable_stat': quota.agy.executable_stat(executable), 'models': rows}))
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ClaudeCheckoutCwdTest(unittest.TestCase):
    """A worker that runs `cd` inside its frozen checkout moves later transcript rows (2026-12-08)."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.cwd = str(self.base / 'repo')
        (self.base / 'repo' / '.git').mkdir(parents=True)
        self.sub = self.base / 'repo' / 'skills' / 'scripts'
        self.sub.mkdir(parents=True)
        (self.base / 'repo' / 'vendor' / 'other' / '.git').mkdir(parents=True)
        (self.base / 'outside').mkdir()
        (self.base / 'repo' / 'link').symlink_to(self.base / 'outside')
        self.session = str(uuid.uuid4())
        self.config = self.base / 'config'
        self.path = self.config / 'projects' / ''.join(c if c.isalnum() or c == '-' else '-' for c in self.cwd) / (self.session + '.jsonl')
        self.path.parent.mkdir(parents=True)
        self.start = '2026-01-01T00:00:00+00:00'
        self.row = {'type': 'user', 'sessionId': self.session, 'cwd': self.cwd,
                    'timestamp': '2026-01-01T00:00:01+00:00', 'message': {'content': 'exact prompt'}}

    def later(self, cwd, **extra):
        row = {'type': 'assistant', 'sessionId': self.session, 'cwd': cwd, 'uuid': str(uuid.uuid4()),
               'timestamp': '2026-01-01T00:00:02+00:00', 'message': {'model': 'opus', 'content': []}, **extra}
        self.path.write_text(json.dumps(self.row) + '\n' + json.dumps(row) + '\n')

    def identify(self):
        return quota.claude_session_identity(self.config, self.cwd, self.session, 'exact prompt', self.start)

    def scan(self):
        return quota.scan_claude(self.path, self.session, self.cwd, self.start, settled=True,
                                 decision_at=int(datetime.fromisoformat('2026-01-01T00:00:03+00:00').timestamp()))

    def test_frozen_cwd_and_its_subdirectories_are_accepted(self):
        for cwd in (self.cwd, str(self.sub.parent), str(self.sub)):
            with self.subTest(cwd=cwd):
                self.later(cwd)
                self.assertEqual(self.identify()['cwd'], self.cwd)
                self.assertEqual(self.scan()['coverage'], 'coverage_clear')
        # A quota row written from a subdirectory is the worker's own evidence, not an unknown source.
        self.later(str(self.sub), isApiErrorMessage=True, error='rate_limit', apiErrorStatus=429,
                   quotaLimits={'status': 'rejected', 'rateLimitType': 'five_hour', 'isUsingOverage': False,
                                'resetsAt': 4102444800})
        result = self.scan()
        self.assertEqual(result['coverage'], 'coverage_clear')
        self.assertEqual([item['signal']['status'] for item in result['quota_observations']], ['exhausted'])

    def test_cwd_outside_the_frozen_checkout_is_refused(self):
        outside = [str(self.base / 'outside'), str(self.base), self.cwd + '-sibling', '/',
                   str(self.base / 'repo' / 'vendor' / 'other'), str(self.base / 'repo' / 'vendor' / 'other' / 'x'),
                   str(self.base / 'repo' / 'link'), str(self.sub / 'missing'), str(self.sub) + '/../..',
                   'skills/scripts']
        (self.base / 'repo' / 'vendor' / 'other' / 'x').mkdir()
        (self.base / 'repo-sibling').mkdir()
        for cwd in outside:
            with self.subTest(cwd=cwd):
                self.later(cwd)
                with self.assertRaisesRegex(ValueError, 'cwd differs from frozen cwd'):
                    self.identify()
                with self.assertRaisesRegex(ValueError, 'cwd is invalid'):
                    self.scan()


class AgyContractTest(unittest.TestCase):
    def test_agy_requires_auto_v1_and_envelope_v1_at_every_ingress(self):
        tasks.require_agy_contract({'contract': 'envelope-v1', 'quota_policy': 'auto-v1'})
        for contract, policy in (('legacy', 'auto-v1'), ('envelope-v1', 'legacy'),
                                 ('envelope-v1', None)):
            with self.subTest(contract=contract, policy=policy), self.assertRaises(ValueError):
                tasks.require_agy_contract({'contract': contract, 'quota_policy': policy})
        # Real ingresses: a legacy-contract or legacy-policy task with an agy attempt refuses
        # every dispatch, observation and acceptance command before any state change.
        for contract, policy in (('legacy', 'auto-v1'), ('envelope-v1', 'legacy')):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                task = {'id': '0011223344556677', 'owner': 'controller', 'contract': contract,
                        'quota_policy': policy, 'state': 'starting', 'fresh_worker': False, 'history': [],
                        'attempts': [{'number': 1, 'kind': 'agy', 'pane': None, 'session': None, 'route': 'herdr1'}]}
                tasks.save_task(root, task)
                common = ['0011223344556677', '--owner', 'controller']
                calls = [
                    ['attempt', *common, '--kind', 'agy', '--model', 'gemini-4-hydrogen-medium', '--effort',
                     'medium', '--reason', 'x', '--route', 'herdr1', '--profile', 'dev', '--reuse-agent'],
                    ['launch-command', *common, '--prompt', 'x'],
                    ['worker-open', *common, '--herdr-session', 'fixture'],
                    ['worker-start', *common],
                    ['helper-start', *common, '--attempt', '1', '--nonce', 'x', '--ordinal', '1'],
                    ['helper-open', *common, '--herdr-session', 'fixture'],
                    ['bind', *common, '--pane', 'pane', '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium'],
                    ['observe', *common, '--transcript', '/safe/transcript'],
                    ['receive', *common, '--file', '/safe/envelope'],
                    ['settle', *common, '--evidence', 'x', '--note', 'x'],
                    ['update', *common, '--state', 'accepted', '--note', 'x', '--evidence', 'x'],
                ]
                for call in calls:
                    with self.subTest(contract=contract, command=call[0]):
                        try:
                            tasks.run(tasks.parser().parse_args(call), root)
                        except ValueError as error:
                            self.assertIn('requires envelope-v1 and auto-v1', str(error))
                            continue
                        except Exception as error:  # a later native path must never be reached
                            self.fail('ingress passed the contract check: ' + repr(error))
                        self.fail('ingress accepted a non-auto-v1 agy task')
                self.assertEqual(tasks.read_task(root, task['id']), task)

    def test_contract_is_checked_at_real_task_ingresses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = {'id': '0011223344556677', 'owner': 'controller', 'contract': 'legacy',
                    'quota_policy': 'auto-v1', 'state': 'starting', 'fresh_worker': False, 'history': [],
                    'attempts': [{'kind': 'agy', 'pane': None, 'session': None, 'route': 'herdr1'}]}
            tasks.save_task(root, task)
            common = ['0011223344556677', '--owner', 'controller']
            calls = [
                ['launch-command', *common, '--prompt', 'x'],
                ['bind', *common, '--pane', 'pane'],
                ['observe', *common, '--transcript', '/safe/transcript'],
                ['receive', *common, '--file', '/safe/envelope'],
                ['settle', *common, '--evidence', 'x', '--note', 'x'],
                ['update', *common, '--state', 'accepted', '--note', 'x'],
            ]
            for call in calls:
                with self.subTest(command=call[0]), self.assertRaisesRegex(ValueError, 'requires envelope-v1 and auto-v1'):
                    tasks.run(tasks.parser().parse_args(call), root)

    def test_auto_v1_attempt_requires_current_matching_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task = {'id': '0011223344556677', 'owner': 'controller', 'contract': 'envelope-v1',
                    'quota_policy': 'auto-v1', 'state': 'queued', 'attempts': [], 'max_attempts': 3}
            tasks.save_task(root, task)
            args = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller',
                                              '--kind', 'agy', '--model', 'gemini-4-hydrogen-high',
                                              '--effort', 'high', '--reason', 'fixture', '--profile', 'dev',
                                              '--route', 'herdr1', '--default-plan', '/safe/plan'])
            with patch.dict(os.environ, COS_STATE_DIR=str(root), COS_CALLER_CONTEXT=fixture_caller(root, 'controller')), \
                    self.assertRaisesRegex(ValueError, 'registered quota selection'):
                tasks.run(args, root)
            self.assertEqual(tasks.read_task(root, task['id'])['attempts'], [])


class NativeQuotaTest(unittest.TestCase):
    def test_tool_route_and_author_filters_run_before_quota_choice(self):
        root = Path('/fixture/task')
        task = {'id': '0011223344556677', 'origin': {'receipt_sha256': 'a' * 64},
                'workspace_mode': 'no_repository'}
        document = {'schema': 'quota-selection-request-v1', 'task_id': task['id'], 'owner_epoch': 'b' * 64,
            'origin_receipt_sha256': 'a' * 64, 'work_type': 'Documents, PRDs', 'stage': None,
            'review_author': None, 'failed_check': False, 'long_work': False, 'base_models': None,
            'profile': 'writing', 'route': 'herdr1', 'allowed_harnesses': ['codex', 'claude', 'agy'],
            'required_tools': [], 'plans': {name: {'path': str(root / (name + '.json')), 'sha256': 'c' * 64}
                                           for name in ('codex', 'claude', 'agy')}}
        result = quota.selection_request(document, task, root, 'b' * 64)
        self.assertEqual(result['authority'], 'proposal_only')
        self.assertEqual(result['candidates'], ['agy', 'claude'])
        self.assertEqual(result['excluded'], [{'candidate': 'codex', 'reason': 'repository_not_declared'}])
        document['route'] = 'hc'
        result = quota.selection_request(document, task, root, 'b' * 64)
        self.assertEqual(result['candidates'], ['agy', 'claude'])
        self.assertEqual(result['excluded'], [{'candidate': 'codex', 'reason': 'repository_not_declared'}])
        changed = dict(document, owner_epoch='f' * 64)
        with self.assertRaisesRegex(ValueError, 'scope or schema'):
            quota.selection_request(changed, task, root, 'b' * 64)
        changed = dict(document, plans={'claude': {'path': '/foreign/plan', 'sha256': 'c' * 64}})
        with self.assertRaisesRegex(ValueError, 'task-contained prepared plan'):
            quota.selection_request(changed, task, root, 'b' * 64)
        changed = dict(document, allowed_harnesses=[{}])
        with self.assertRaisesRegex(ValueError, 'invalid boundaries'):
            quota.selection_request(changed, task, root, 'b' * 64)

    def test_worker_rows_preserve_default_and_existing_model_cells(self):
        cases = [
            ('Implementation, well specified', None, 'agy', ('sonnet', 'medium'), ('gpt-6.1-sol', 'high')),
            ('Implementation, ambiguous, multi-file or migration', 'plan', 'agy', ('opus', 'high'), ('gpt-6.1-sol', 'xhigh')),
            ('Implementation, ambiguous, multi-file or migration', 'build', 'agy', ('opus', 'high'), ('gpt-6.1-terra', 'medium')),
            ('Implementation, ambiguous, multi-file or migration', 'failed-check fix', 'agy', ('opus', 'high'), ('gpt-6.1-terra', 'high')),
            ('Implementation, exacting', None, 'agy', ('opus', 'high'), ('gpt-6.1-sol', 'max')),
            ('Small edits, extraction', None, 'either', ('haiku', 'medium'), ('gpt-6-luna', 'low')),
            ('Review, security', None, 'review', ('opus', 'high'), ('gpt-6.1-sol', 'high')),
            ('Research, many sources', 'readers', 'agy', ('haiku', 'medium'), None),
            ('Research, many sources', 'synthesis', 'agy', ('opus', 'high'), None),
            ('Documents, PRDs', None, 'agy', ('opus', 'high'), None),
            ('Operations, infrastructure changes', None, 'either', ('opus', 'high'), ('gpt-6.1-sol', 'high')),
            ('Daily admin (mail, calendar)', None, 'agy', ('haiku', 'medium'), None),
        ]
        for work, stage, default, claude, codex in cases:
            with self.subTest(work=work, stage=stage):
                row = quota.work_row(work, stage=stage, review_author='claude' if default == 'review' else None)
                self.assertEqual(row['default'], default)
                self.assertEqual(tuple(row['cells']['claude'].values()), claude)
                actual = row['cells']['codex']
                self.assertEqual(tuple(actual.values()) if actual else None, codex)
                if codex is None:
                    self.assertEqual(row['codex_quota_fallback'], {'model': 'gpt-6.1-sol', 'effort': 'high',
                                                                  'source_row': 'Operations, infrastructure changes'})
                self.assertEqual(row['cells']['agy'], quota.agy_cell(work, stage=stage))
        self.assertEqual(quota.work_row('Review, security', review_author='codex')['order'], ['agy', 'claude'])
        self.assertEqual(quota.work_row('Review, security', review_author='agy')['order'], ['codex', 'claude'])
        self.assertEqual(quota.work_row('Implementation, exacting', long_work=True)['cells']['claude']['effort'], 'xhigh')
        base = {'claude': 'sonnet', 'codex': 'gpt-fixture'}
        check = quota.work_row('Checkable output (tests, verifier)', base_models=base, failed_check=True)
        self.assertEqual(check['cells']['codex'], {'model': 'gpt-fixture', 'effort': 'high'})
        self.assertEqual(check['cells']['agy']['model'], 'gemini-4-hydrogen-high')
        for invalid in [('CoS itself', None), ('Research, many sources', None),
                        ('Implementation, ambiguous, multi-file or migration', 'unknown')]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                quota.work_row(invalid[0], stage=invalid[1])

    def test_eligibility_skip_is_distinct_from_security_stop(self):
        order = ['codex', 'claude', 'agy']
        evidence = {'codex': {'status': 'infeasible', 'reason': 'no_declared_repository'},
                    'claude': {'status': 'eligible'}, 'agy': {'status': 'eligible'}}
        proposal = quota.eligible_candidates(order, evidence)
        self.assertEqual(proposal['candidates'], ['claude', 'agy'])
        self.assertEqual(proposal['skipped'], [{'candidate': 'codex', 'reason': 'no_declared_repository'}])
        evidence['codex'] = {'status': 'technical_block', 'reason': 'codex_trust_converge_required'}
        self.assertEqual(quota.eligible_candidates(order, evidence),
                         {'status': 'technical_block', 'candidate': 'codex', 'reason': 'codex_trust_converge_required'})
        evidence['codex'] = {'status': 'infeasible'}
        with self.assertRaises(ValueError):
            quota.eligible_candidates(order, evidence)
    def test_decision_is_recomputed_from_registered_native_evidence(self):
        context = {'task': 'fixture', 'owner_epoch': 'epoch', 'lineage': 'lineage'}
        candidates = ['codex', 'claude']
        signals = {'codex': {'status': 'unknown', 'reason': 'no_positive'}}
        proposal = quota.selection_proposal(context, candidates, signals, 100)
        self.assertEqual(proposal['outcome']['launch_basis'], 'preferred_unknown')
        self.assertEqual(proposal['expires_at'], 160)
        alternate_positive = dict(signals, claude={'status': 'available', 'observed_at': 99, 'valid_until': 101})
        self.assertEqual(quota.selection_proposal(context, candidates, alternate_positive, 100)['expires_at'], 160)
        self.assertTrue(quota.proposal_still_matches(proposal, context, candidates, alternate_positive, 101))
        self.assertTrue(quota.proposal_still_matches(proposal, context, candidates, signals, 159))
        self.assertFalse(quota.proposal_still_matches(proposal, context, candidates, signals, 160))
        self.assertFalse(quota.proposal_still_matches(dict(proposal, expires_at=161), context, candidates, signals, 101))
        self.assertFalse(quota.proposal_still_matches(proposal, dict(context, owner_epoch='other'), candidates, signals, 101))
        self.assertFalse(quota.proposal_still_matches(proposal, context, candidates,
            {'codex': {'status': 'unknown', 'reason': 'changed'}}, 101))
        positive = {'codex': {'status': 'available', 'observed_at': 90, 'valid_until': 125}}
        proposal = quota.selection_proposal(context, candidates, positive, 100)
        self.assertEqual(proposal['outcome']['launch_basis'], 'positive')
        self.assertEqual(proposal['expires_at'], 125)
        self.assertFalse(quota.proposal_still_matches(dict(proposal, expires_at=150), context, candidates, positive, 101))
        self.assertFalse(quota.proposal_still_matches(proposal, context, candidates, positive, 125))
        self.assertEqual(quota.selection_proposal(context, candidates, positive, 150)['outcome']['launch_basis'], 'preferred_unknown')
        negative = {'codex': {'status': 'exhausted', 'reset': 110}}
        proposal = quota.selection_proposal(context, candidates, negative, 100)
        self.assertEqual(proposal['outcome']['selected'], 'claude')
        self.assertEqual(proposal['expires_at'], 110)
        self.assertFalse(quota.proposal_still_matches(proposal, context, candidates, negative, 110))
    AGY_ROWS = [
        ('Implementation, well specified', None, 'gemini-4-hydrogen-medium'),
        ('Implementation, ambiguous, multi-file or migration', 'plan',
         ('gemini-4-neon-xhigh', 'gemini-4-neon-high', 'gemini-4-hydrogen-high')),
        ('Implementation, ambiguous, multi-file or migration', 'build', 'gemini-4-hydrogen-medium'),
        ('Implementation, ambiguous, multi-file or migration', 'failed-check fix', 'gemini-4-hydrogen-high'),
        ('Implementation, exacting', None, ('gemini-4-neon-xhigh', 'gemini-4-neon-high', 'gemini-4-hydrogen-high')),
        ('Small edits, extraction', None, 'gemini-4-hydrogen-medium'),
        ('Review, security', None, ('gemini-4-neon-high', 'gemini-4-hydrogen-high')),
        ('Research, many sources', 'readers', 'gemini-4-hydrogen-medium'),
        ('Research, many sources', 'synthesis', ('gemini-4-neon-high', 'gemini-4-hydrogen-high')),
        ('Documents, PRDs', None, ('gemini-4-neon-high', 'gemini-4-hydrogen-high')),
        ('Operations, infrastructure changes', None, 'gemini-4-hydrogen-high'),
        ('Daily admin (mail, calendar)', None, 'gemini-4-hydrogen-medium'),
        ('Checkable output (tests, verifier)', None, 'gemini-4-hydrogen-low'),
    ]

    def test_agy_cells_and_universal_failed_check_override(self):
        for work, stage, model in self.AGY_ROWS:
            first = model[0] if isinstance(model, tuple) else model
            cell = quota.agy_cell(work, stage=stage)
            self.assertEqual((cell['model'], cell['effort']), (first, quota.agy.VARIANTS[first]))
            self.assertEqual(quota.agy_cell(work, stage=stage, failed_check=True),
                             {'model': 'gemini-4-hydrogen-high', 'effort': 'high', 'profile_isolated': False})
        for work, stage in [('CoS itself', None), ('Implementation, well specified', 'plan'),
                            ('Research, many sources', None)]:
            with self.assertRaises(ValueError):
                quota.agy_cell(work, stage=stage, failed_check=True)

    def test_agy_alternatives_shape_and_single_rows_unchanged(self):
        for work, stage, model in self.AGY_ROWS:
            with self.subTest(work=work, stage=stage):
                cell = quota.agy_cell(work, stage=stage)
                if not isinstance(model, tuple):
                    # Same bytes as before alternatives existed, so these rows keep their context hashes.
                    self.assertEqual(cell, {'model': model, 'effort': quota.agy.VARIANTS[model], 'profile_isolated': False})
                    continue
                alternatives = [{'model': item, 'effort': quota.agy.VARIANTS[item]} for item in model]
                self.assertEqual(cell, {'model': model[0], 'effort': quota.agy.VARIANTS[model[0]],
                                        'profile_isolated': False, 'alternatives': alternatives})
                # Every row with an alternative ends at the strongest approved hydrogen pair; helium never appears.
                self.assertEqual(alternatives[-1], {'model': 'gemini-4-hydrogen-high', 'effort': 'high'})
                self.assertTrue(all(item in quota.agy.VARIANTS for item in model))
                row = quota.work_row(work, stage=stage, review_author='codex' if work == 'Review, security' else None)
                self.assertEqual(row['cells']['agy'], cell)

    def test_resolve_agy_cell_takes_first_catalog_alternative(self):
        alternatives = [{'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}, {'model': 'gemini-4-neon-high', 'effort': 'high'},
                        {'model': 'gemini-4-hydrogen-high', 'effort': 'high'}]
        cell = {'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh', 'profile_isolated': False, 'alternatives': alternatives}
        everything = frozenset(quota.agy.VARIANTS.items())
        cases = [(everything, 0), (everything - {('gemini-4-neon-xhigh', 'xhigh')}, 1),
                 (frozenset({('gemini-4-hydrogen-low', 'low'), ('gemini-4-hydrogen-high', 'high')}), 2)]
        for available, index in cases:
            with self.subTest(index=index):
                choice = alternatives[index]
                self.assertEqual(quota.resolve_agy_cell(cell, available),
                                 dict(cell, model=choice['model'], effort=choice['effort'], alternative_index=index))
        self.assertNotIn('alternative_index', cell)
        # A pair matches only with its own effort; nothing matching names every alternative in row order.
        with self.assertRaisesRegex(ValueError, r'^agy catalog lists none of the row alternatives: gemini-4-neon-xhigh/xhigh, '
                                                r'gemini-4-neon-high/high, gemini-4-hydrogen-high/high$'):
            quota.resolve_agy_cell(cell, frozenset({('gemini-4-neon-high', 'xhigh'), ('gemini-4-hydrogen-medium', 'medium')}))
        single = quota.agy_cell('Operations, infrastructure changes')
        self.assertEqual(quota.resolve_agy_cell(single, everything), dict(single, alternative_index=0))
        with self.assertRaisesRegex(ValueError, r'row alternatives: gemini-4-hydrogen-high/high$'):
            quota.resolve_agy_cell(single, frozenset())

    def test_catalog_variants_pins_digest_and_needs_id_and_label(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            executable = directory / 'agy-binary'
            executable.write_bytes(b'synthetic agy fixture')
            executable.chmod(0o700)
            path = directory / 'agy-catalog.json'
            digest = write_agy_catalog(path, executable, ['gemini-4-hydrogen-high', 'gemini-4-neon-high'], extra=[
                {'id': 'gemini-4-hydrogen-low', 'label': 'Gemini Hydrogen (Low)'},
                {'id': 'gemini-4-neon-xhigh', 'label': 'Gemini 4 Hydrogen (XHigh)'},
                {'id': 'gemini-4-hydrogen-medium', 'label': 'Gemini 4 Hydrogen (Medium)'},
                {'id': 'gemini-4-hydrogen-medium', 'label': 'Gemini 4 Hydrogen (Medium)'},
                {'id': 'gemini-4-hydrogen-xhigh', 'label': 'Gemini 4 Hydrogen (XHigh)'},
                {'id': 'gemini-helium-high', 'label': 'Gemini Helium (High)'}])
            # Both label forms count; a wrong label, a duplicated id and ids outside VARIANTS do not.
            self.assertEqual(quota.agy.catalog_variants(path, digest),
                             frozenset({('gemini-4-hydrogen-high', 'high'), ('gemini-4-neon-high', 'high'),
                                        ('gemini-4-hydrogen-low', 'low')}))
            with self.assertRaisesRegex(ValueError, 'agy catalog changed since preparation'):
                quota.agy.catalog_variants(path, '0' * 64)
            executable.write_bytes(b'replaced synthetic agy fixture')
            with self.assertRaisesRegex(ValueError, 'agy catalog executable stat changed'):
                quota.agy.catalog_variants(path, digest)

    def test_owner_candidate_order_and_review_author_separation(self):
        self.assertEqual(quota.candidate_order('agy'), ['agy', 'codex', 'claude'])
        self.assertEqual(quota.candidate_order('either'), ['agy', 'codex', 'claude'])
        self.assertEqual(quota.candidate_order('codex'), ['codex', 'agy', 'claude'])
        self.assertEqual(quota.candidate_order('claude'), ['claude', 'agy', 'codex'])
        for author in ('codex', 'claude', 'agy'):
            self.assertEqual(quota.candidate_order('review', review_author=author),
                             [item for item in ('agy', 'codex', 'claude') if item != author])
        for preferred, author in (('review', None), ('codex', 'claude'), ('unknown', None)):
            with self.assertRaises(ValueError):
                quota.candidate_order(preferred, review_author=author)

    def claude(self):
        return {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit',
                'apiErrorStatus': 429, 'quotaLimits': {'status': 'rejected', 'resetsAt': 101,
                'rateLimitType': 'five_hour', 'isUsingOverage': False}}

    def rpc(self):
        return {'ordinaryUsageAllowed': True, 'rateLimits': {'limitId': 'codex',
                'spendControlReached': False, 'primary': {'usedPercent': 20,
                'windowDurationMins': 300, 'resetsAt': 200}, 'secondary': None}}

    def test_claude_native_discriminators_and_scope(self):
        record = self.claude()
        self.assertEqual(quota.claude_quota(record, 100)['status'], 'exhausted')
        for field, value in [('type', 'user'), ('isApiErrorMessage', False),
                             ('error', 'other'), ('apiErrorStatus', 500)]:
            changed = self.claude(); changed[field] = value
            with self.subTest(field=field): self.assertEqual(quota.claude_quota(changed, 100)['status'], 'unknown')
        for field, value in [('status', 'allowed'), ('resetsAt', 100)]:
            changed = self.claude(); changed['quotaLimits'][field] = value
            with self.subTest(field=field): self.assertEqual(quota.claude_quota(changed, 100)['status'], 'unknown')
        for field, value in [('rateLimitType', 'future-scope'), ('isUsingOverage', True)]:
            changed = self.claude(); changed['quotaLimits'][field] = value
            with self.subTest(field=field): self.assertEqual(quota.claude_quota(changed, 100)['status'], 'adapter_block')
        record['apiErrorParams'] = {'rate_limit_info': {'resetsAt': 102}}
        self.assertEqual(quota.claude_quota(record, 100)['status'], 'adapter_block')

    def test_codex_rpc_requires_explicit_ordinary_allowance(self):
        result = self.rpc()
        self.assertEqual(quota.codex_rpc(result, 100)['status'], 'available')
        for key in ('ordinaryUsageAllowed',):
            changed = self.rpc(); changed.pop(key)
            self.assertEqual(quota.codex_rpc(changed, 100)['status'], 'unknown')
        changed = self.rpc(); changed['rateLimits']['spendControlReached'] = None
        self.assertEqual(quota.codex_rpc(changed, 100)['status'], 'unknown')
        for field, value in [('usedPercent', float('nan')), ('resetsAt', 100)]:
            changed = self.rpc(); changed['rateLimits']['primary'][field] = value
            with self.subTest(field=field): self.assertEqual(quota.codex_rpc(changed, 100)['status'], 'unknown')
        changed = self.rpc(); changed['ordinaryUsageAllowed'] = False
        changed['rateLimits']['primary']['usedPercent'] = 100
        self.assertEqual(quota.codex_rpc(changed, 100)['status'], 'exhausted')
        changed['ordinaryUsageAllowed'] = True
        self.assertEqual(quota.codex_rpc(changed, 100)['status'], 'unknown')
        changed['ordinaryUsageAllowed'] = False; changed['rateLimits']['primary']['resetsAt'] = 100
        self.assertEqual(quota.codex_rpc(changed, 100)['status'], 'unknown')

    def test_codex_rollout_never_infers_positive_from_under_limit(self):
        event = {'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits':
                 {'limit_id': 'codex', 'primary': {'used_percent': 99, 'window_minutes': 300,
                                                   'resets_at': 200}, 'secondary': None}}}
        self.assertEqual(quota.codex_rollout(event, 100)['status'], 'unknown')
        event['payload']['rate_limits']['primary']['used_percent'] = 100
        self.assertEqual(quota.codex_rollout(event, 100)['status'], 'exhausted')
        event['payload']['rate_limits']['primary']['resets_at'] = 100
        self.assertEqual(quota.codex_rollout(event, 100)['status'], 'unknown')

    def test_unknown_preferred_starts_before_available_alternate(self):
        result = quota.select(['codex', 'claude'], {'claude': {'status': 'available'}}, 100)
        self.assertEqual((result.get('selected'), result.get('launch_basis')), ('codex', 'preferred_unknown'))
        result = quota.select(['codex', 'claude'], {'codex': {'status': 'exhausted', 'reset': 101}}, 100)
        self.assertEqual((result['selected'], result['launch_basis'], result['skipped']),
                         ('claude', 'preferred_unknown', ['codex']))
        result = quota.select(['codex'], {'codex': {'status': 'exhausted', 'reset': 100}}, 100)
        self.assertEqual(result['launch_basis'], 'preferred_unknown')
        self.assertEqual(quota.select(['codex'], {'codex': {'status': 'adapter_block', 'reason': 'x'}}, 100)['status'], 'technical_block')
        self.assertEqual(quota.select(['codex'], {'codex': {'status': 'unavailable', 'reason': 'x'}}, 100)['status'], 'technical_block')



class QuotaPlanGateTest(unittest.TestCase):
    """Plan section 7 Q-gates on the pure native classifiers and selector.

    Field names follow native-shapes.json: the Claude primary sample's quotaLimits fields and the
    saved camelCase app-server RPC result/rateLimits fields; the Codex rollout token_count is the
    snake_case persisted shape. Times are fake-clock fixtures (now=100).
    """
    NOW = 100

    def claude(self, **quota_fields):
        limits = {'status': 'rejected', 'resetsAt': 200, 'unifiedRateLimitFallbackAvailable': False,
                  'rateLimitType': 'five_hour', 'overageStatus': 'rejected',
                  'overageDisabledReason': 'org_level_disabled', 'upgradePaths': [], 'isUsingOverage': False}
        limits.update(quota_fields)
        return {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit', 'apiErrorStatus': 429,
                'apiError': 'rate_limit', 'isSidechain': False, 'quotaLimits': limits,
                'message': {'content': [{'type': 'text', 'text': "You've hit your limit"}]}}

    def rpc(self, used=20, reset=300, allowed=True, spend=False, **extra):
        rate = {'credits': None, 'individualLimit': None, 'limitId': 'codex', 'limitName': None,
                'normalModelSlug': None, 'planType': 'pro', 'rateLimitReachedType': None,
                'primary': {'usedPercent': used, 'windowDurationMins': 300, 'resetsAt': reset},
                'secondary': None, 'spendControlReached': spend}
        rate.update(extra)
        return {'accountId': 'acct', 'ordinaryUsageAllowed': allowed, 'rateLimitResetCredits': None,
                'rateLimitUpsell': None, 'rateLimits': rate, 'rateLimitsByLimitId': {'codex': rate}}

    def rollout(self, used=100, reset=300, **extra):
        limits = {'limit_id': 'codex', 'limit_name': None, 'credits': None, 'plan_type': 'pro',
                  'primary': {'used_percent': used, 'window_minutes': 300, 'resets_at': reset},
                  'secondary': None, 'rate_limit_reached_type': None, 'spend_control_reached': None}
        limits.update(extra)
        return {'type': 'event_msg', 'payload': {'type': 'token_count', 'info': None, 'rate_limits': limits}}

    def test_all_exhausted_starts_no_worker_and_requests_owner_once(self):
        signals = {'codex': quota.codex_rpc(self.rpc(used=100, allowed=False), self.NOW),
                   'claude': quota.claude_quota(self.claude(), self.NOW)}
        self.assertEqual({name: value['status'] for name, value in signals.items()},
                         {'codex': 'exhausted', 'claude': 'exhausted'})
        outcome = quota.select(['codex', 'claude'], signals, self.NOW)
        self.assertEqual(outcome, {'status': 'needs_owner', 'selected': None, 'skipped': ['codex', 'claude']})
        proposal = quota.selection_proposal({'task': 'fixture'}, ['codex', 'claude'], signals, self.NOW)
        self.assertEqual(proposal['outcome']['status'], 'needs_owner')
        self.assertIsNone(proposal['outcome']['selected'])
        # One composed owner outcome per round: the same evidence yields the same single outcome.
        self.assertEqual(quota.selection_proposal({'task': 'fixture'}, ['codex', 'claude'], signals, self.NOW),
                         proposal)
        # An unsupported agy (route-ineligible on hc) is not a fictitious third negative.
        self.assertEqual(quota.select(['codex', 'claude', 'agy'], signals, self.NOW)['selected'], 'agy')
        self.assertEqual(quota.select(['codex', 'claude', 'agy'], signals, self.NOW)['launch_basis'], 'preferred_unknown')

    def test_unknown_timeout_is_neither_available_nor_exhausted(self):
        for value in (None, {}, {'error': 'timeout'}, {'rateLimits': None}, {'result': 'login ok'}):
            with self.subTest(rpc=value):
                self.assertEqual(quota.codex_rpc(value, self.NOW)['status'], 'unknown')
        for record in ({'type': 'system', 'subtype': 'init', 'model': 'opus'},
                       {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Usage limit reached'}]}},
                       {'type': 'user', 'toolUseResult': 'Error: permission dialog'}):
            with self.subTest(record=record):
                self.assertEqual(quota.claude_quota(record, self.NOW)['status'], 'unknown')
        unknown = quota.unknown('timeout')
        self.assertEqual(unknown, {'status': 'unknown', 'reason': 'timeout', 'reset': None})
        outcome = quota.select(['codex', 'claude'], {'codex': unknown}, self.NOW)
        self.assertEqual((outcome['selected'], outcome['launch_basis'], outcome['skipped']),
                         ('codex', 'preferred_unknown', []))

    def test_stale_or_reset_passed_requires_reprobe(self):
        positive = dict(quota.codex_rpc(self.rpc(), self.NOW), observed_at=self.NOW - 60, valid_until=self.NOW + 60)
        proposal = quota.selection_proposal({'task': 'fixture'}, ['claude', 'codex'],
                                            {'claude': {'status': 'unknown', 'reason': 'x'}, 'codex': positive}, self.NOW)
        self.assertEqual(proposal['outcome']['launch_basis'], 'preferred_unknown')
        fresh = dict(positive, observed_at=self.NOW - 10)
        proposal = quota.selection_proposal({'task': 'fixture'}, ['codex'], {'codex': fresh}, self.NOW)
        self.assertEqual(proposal['outcome']['launch_basis'], 'positive')
        stale = quota.selection_proposal({'task': 'fixture'}, ['codex'], {'codex': positive}, self.NOW)
        self.assertEqual(stale['outcome']['launch_basis'], 'preferred_unknown')
        # A negative whose reset has elapsed no longer skips; it needs a new read.
        elapsed = {'status': 'exhausted', 'reason': 'ordinary_window_reached', 'reset': self.NOW}
        outcome = quota.select(['codex', 'claude'], {'codex': elapsed}, self.NOW)
        self.assertEqual((outcome['selected'], outcome['launch_basis'], outcome['skipped']),
                         ('codex', 'preferred_unknown', []))
        self.assertEqual(quota.codex_rpc(self.rpc(used=100, reset=self.NOW, allowed=False), self.NOW)['status'], 'unknown')
        self.assertEqual(quota.claude_quota(self.claude(resetsAt=self.NOW), self.NOW)['status'], 'unknown')

    def test_credit_balance_and_reset_offer_do_not_drive_spending(self):
        for extra in ({'credits': {'balance': 0, 'hasCredits': False}}, {'credits': {'balance': 100, 'hasCredits': True}}):
            result = self.rpc(**extra)
            result['rateLimitResetCredits'] = {'available': 1}
            self.assertEqual(quota.codex_rpc(result, self.NOW)['status'], 'available')
        spent = self.rpc(spend=True)
        self.assertEqual(quota.codex_rpc(spent, self.NOW)['status'], 'unknown')
        offer = self.rpc(allowed=None)
        offer['rateLimitUpsell'] = {'offer': 'buy credits'}
        self.assertEqual(quota.codex_rpc(offer, self.NOW)['status'], 'unknown')
        reached = self.rpc(used=100, allowed=False)
        reached['rateLimitResetCredits'] = {'available': 1}
        self.assertEqual(quota.codex_rpc(reached, self.NOW)['status'], 'exhausted')
        source = Path(quota.__file__).read_text()
        for action in ('rateLimitResetCredits', 'purchase', 'upgrade'):
            self.assertNotIn(action + '(', source)

    def test_unknown_only_round_starts_eligible_preferred_without_quota_claim(self):
        for order in (['codex', 'claude', 'agy'], ['claude', 'codex', 'agy'], ['agy', 'codex', 'claude']):
            signals = {name: quota.unknown('unsupported_status_source') for name in order}
            outcome = quota.select(order, signals, self.NOW)
            with self.subTest(order=order):
                self.assertEqual(outcome, {'status': 'selected', 'selected': order[0],
                                           'launch_basis': 'preferred_unknown', 'skipped': []})
                proposal = quota.selection_proposal({'task': 'fixture'}, order, signals, self.NOW)
                self.assertEqual(proposal['outcome']['selected'], order[0])
                self.assertNotEqual(proposal['outcome']['status'], 'needs_owner')
        self.assertEqual(quota.select(['codex'], {}, self.NOW).get('launch_basis'), 'preferred_unknown')

    def test_rollout_and_rpc_shapes_are_not_interchangeable(self):
        under = self.rollout(used=20)
        self.assertEqual(quota.codex_rollout(under, self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rollout(self.rollout(), self.NOW)['status'], 'exhausted')
        # Snake_case rollout content handed to the RPC parser (or the reverse) proves nothing.
        self.assertEqual(quota.codex_rpc(under['payload'], self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rpc(under['payload']['rate_limits'], self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rollout({'type': 'event_msg', 'payload': self.rpc()}, self.NOW)['status'], 'unknown')
        mixed = self.rpc()
        mixed['rateLimits']['primary'] = {'used_percent': 20, 'resets_at': 300}
        self.assertEqual(quota.codex_rpc(mixed, self.NOW)['status'], 'unknown')
        # Null spend/reached fields are not an ordinary-usage allowance.
        null_allowance = self.rpc(allowed=None, spend=None)
        self.assertEqual(quota.codex_rpc(null_allowance, self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rpc(self.rpc(spend=None), self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rpc(self.rpc(), self.NOW)['status'], 'available')

    def test_claude_quota_limits_future_reset_is_the_only_native_fallback_trigger(self):
        self.assertEqual(quota.claude_quota(self.claude(), self.NOW),
                         {'status': 'exhausted', 'reason': 'five_hour', 'reset': 200})
        self.assertEqual(quota.claude_quota(self.claude(rateLimitType='seven_day'), self.NOW)['status'], 'exhausted')
        removals = {'type': ('type', 'user'), 'isApiErrorMessage': ('isApiErrorMessage', False),
                    'error': ('error', 'invalid_request'), 'status429': ('apiErrorStatus', 500)}
        for name, (field, value) in removals.items():
            record = self.claude()
            record[field] = value
            with self.subTest(top=name):
                self.assertEqual(quota.claude_quota(record, self.NOW)['status'], 'unknown')
        for field, value in (('status', 'allowed_warning'), ('resetsAt', self.NOW), ('resetsAt', '200'),
                             ('resetsAt', None)):
            with self.subTest(limit=field, value=value):
                self.assertEqual(quota.claude_quota(self.claude(**{field: value}), self.NOW)['status'], 'unknown')
        missing = self.claude()
        missing.pop('quotaLimits')
        self.assertEqual(quota.claude_quota(missing, self.NOW)['status'], 'unknown')
        unrelated = {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit', 'apiErrorStatus': 429,
                     'message': {'content': [{'type': 'text', 'text': 'API Error: 429'}]}}
        self.assertEqual(quota.claude_quota(unrelated, self.NOW)['status'], 'unknown')
        self.assertEqual(quota.claude_quota("You've hit your limit · resets 3pm", self.NOW)['status'], 'unknown')
        # Only the exhausted preferred is skipped; an unknown one is never skipped.
        signals = {'claude': quota.claude_quota(self.claude(), self.NOW)}
        self.assertEqual(quota.select(['claude', 'codex'], signals, self.NOW)['selected'], 'codex')
        signals = {'claude': quota.claude_quota(unrelated, self.NOW)}
        self.assertEqual(quota.select(['claude', 'codex'], signals, self.NOW)['selected'], 'claude')
        conflicting = self.claude()
        conflicting['apiErrorParams'] = {'rate_limit_info': {'resetsAt': 999}}
        self.assertEqual(quota.claude_quota(conflicting, self.NOW)['status'], 'adapter_block')

    def test_codex_native_reached_window_is_not_credit_or_spend_denial(self):
        self.assertEqual(quota.codex_rollout(self.rollout(), self.NOW),
                         {'status': 'exhausted', 'reason': 'ordinary_window_reached', 'reset': 300})
        self.assertEqual(quota.codex_rollout(self.rollout(used=99.9), self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rollout(self.rollout(credits={'balance': 0}), self.NOW)['status'], 'exhausted')
        self.assertEqual(quota.codex_rollout(self.rollout(used=20, credits={'balance': 0},
                                                          rate_limit_reached_type='credits'), self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rollout(self.rollout(limit_id=None), self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rpc(self.rpc(used=100, allowed=False), self.NOW)['status'], 'exhausted')
        self.assertEqual(quota.codex_rpc(self.rpc(used=99, allowed=False), self.NOW)['status'], 'unknown')
        self.assertEqual(quota.codex_rpc(self.rpc(used=20, allowed=False, spend=True,
                                                  rateLimitReachedType='credits'), self.NOW)['status'], 'unknown')
        # A verified negative skips only its exact candidate.
        signals = {'codex': quota.codex_rollout(self.rollout(), self.NOW)}
        outcome = quota.select(['codex', 'claude', 'agy'], signals, self.NOW)
        self.assertEqual((outcome['selected'], outcome['skipped']), ('claude', ['codex']))

    def test_unlisted_claude_quota_scope_reports_technical_block(self):
        for fields in ({'rateLimitType': 'seven_day_opus'}, {'rateLimitType': 'fixture_future_scope'},
                       {'isUsingOverage': True}, {'isUsingOverage': None}):
            signal = quota.claude_quota(self.claude(**fields), self.NOW)
            with self.subTest(fields=fields):
                self.assertEqual(signal['status'], 'adapter_block')
                outcome = quota.select(['claude', 'codex'], {'claude': signal}, self.NOW)
                self.assertEqual(outcome['status'], 'technical_block')
                self.assertIsNone(outcome['selected'])
                self.assertNotIn('needs_owner', json.dumps(outcome))
        valid = quota.select(['claude', 'codex'], {'claude': quota.claude_quota(self.claude(), self.NOW)}, self.NOW)
        self.assertEqual(valid['selected'], 'codex')

    def test_each_row_freezes_feasible_fallback_cwd_before_quota(self):
        """Plan section 2 rows x workspace mode: infeasible candidates skip before quota, never as exhausted."""
        root = Path('/fixture/task')
        task = {'id': '0011223344556677', 'origin': {'receipt_sha256': 'a' * 64}}
        rows = [('Implementation, well specified', None, None), ('Implementation, exacting', None, None),
                ('Implementation, ambiguous, multi-file or migration', 'build', None),
                ('Small edits, extraction', None, None), ('Review, security', None, 'claude'),
                ('Research, many sources', 'readers', None), ('Documents, PRDs', None, None),
                ('Operations, infrastructure changes', None, None), ('Daily admin (mail, calendar)', None, None)]
        for work, stage, author in rows:
            for mode in ('repository_read', 'repository_write', 'no_repository'):
                for route in ('herdr1', 'hc'):
                    document = {'schema': 'quota-selection-request-v1', 'task_id': task['id'], 'owner_epoch': 'b' * 64,
                        'origin_receipt_sha256': 'a' * 64, 'work_type': work, 'stage': stage, 'review_author': author,
                        'failed_check': False, 'long_work': False, 'base_models': None, 'profile': 'dev', 'route': route,
                        'allowed_harnesses': ['codex', 'claude', 'agy'], 'required_tools': [],
                        'plans': {name: {'path': str(root / (name + '.json')), 'sha256': 'c' * 64}
                                  for name in ('codex', 'claude', 'agy')}}
                    with self.subTest(work=work, mode=mode, route=route):
                        order = quota.work_row(work, stage=stage, review_author=author)['order']
                        expected = [name for name in order if not (name == 'codex' and mode == 'no_repository')]
                        if not expected:
                            with self.assertRaisesRegex(ValueError, 'no eligible candidate'):
                                quota.selection_request(document, dict(task, workspace_mode=mode), root, 'b' * 64)
                            continue
                        result = quota.selection_request(document, dict(task, workspace_mode=mode), root, 'b' * 64)
                        self.assertEqual(result['candidates'], expected)
                        reasons = {item['candidate']: item['reason'] for item in result['excluded']}
                        if mode == 'no_repository' and 'codex' in order:
                            self.assertEqual(reasons['codex'], 'repository_not_declared')
                        self.assertNotIn('exhausted', json.dumps(result))
        # A runtime trust failure on a feasible candidate stops the round; it is not a skip.
        stop = quota.eligible_candidates(['codex', 'claude'], {'codex': {'status': 'technical_block',
            'reason': 'codex_trust_converge_required: /srv/u/Projects/new'}, 'claude': {'status': 'eligible'}})
        self.assertEqual(stop['status'], 'technical_block')
        self.assertIn('converge_required', stop['reason'])

    def test_quota_receipt_preserves_skips_signals_and_reset_times(self):
        signals = {'codex': {'status': 'exhausted', 'reason': 'ordinary_window_reached', 'reset': 4102444800},
                   'claude': quota.unknown('no_verified_native_quota')}
        proposal = quota.selection_proposal({'task': 'fixture'}, ['codex', 'claude', 'agy'], signals, 100)
        self.assertEqual(proposal['outcome']['skipped'], ['codex'])
        self.assertEqual(proposal['outcome']['selected'], 'claude')
        considered = json.dumps({name: signals[name] for name in ('codex', 'claude')}, sort_keys=True,
                                separators=(',', ':'), ensure_ascii=False).encode()
        self.assertEqual(proposal['signals_sha256'], hashlib.sha256(considered).hexdigest())
        changed = dict(signals, codex=dict(signals['codex'], reset=4102444801))
        self.assertNotEqual(quota.selection_proposal({'task': 'fixture'}, ['codex', 'claude', 'agy'], changed, 100)['signals_sha256'],
                            proposal['signals_sha256'])
        self.assertFalse(quota.proposal_still_matches(proposal, {'task': 'fixture'}, ['codex', 'claude', 'agy'], changed, 101))

    def test_frozen_task_hold_survives_pruned_worktree(self):
        import takeover
        with tempfile.TemporaryDirectory() as directory:
            worktree = Path(directory) / 'wt'
            worktree.mkdir()
            source = Path(directory) / 'transcript.jsonl'
            source.write_text('{}\n')
            task = {'id': '0011223344556677', 'state': 'running', 'quota_policy': 'auto-v1',
                    'origin': {'request_key': 'r', 'action_id': 'a', 'receipt_sha256': 'a' * 64}, 'history': []}
            attempt = {'number': 1, 'kind': 'codex', 'execution_context': {'execution_cwd': str(worktree)}}
            event = {'classification': 'policy_rejected', 'operation': None,
                     'source': {'path': str(source), 'sha256': hashlib.sha256(b'{}\n').hexdigest(), 'line': 1}}
            self.assertTrue(quota.record_policy_event(task, attempt, event))
            worktree.rmdir()  # the prune path removes the checkout; the frozen hold does not depend on it
            hold = task['policy_hold']
            self.assertEqual((hold.get('cwd'), hold.get('harness'), hold.get('task')), (str(worktree), 'codex', task['id']))
            self.assertEqual(hold['origin']['request_key'], 'r')
            self.assertEqual(quota.dispatch_gate(task, 'claude', self.NOW), 'policy_hold')
            self.assertIsNone(quota.dispatch_gate(task, 'codex', self.NOW))
            self.assertEqual(takeover.summary(Path(directory), task)['policy_hold'], hold)
            # An unrelated task in the same repository is not pinned by this hold.
            other = {'id': 'ffffffffffffffff', 'state': 'queued', 'cwd': str(worktree.parent)}
            self.assertIsNone(quota.dispatch_gate(other, 'claude', self.NOW))
            # Replaying the same native event never re-holds or bumps the generation.
            self.assertFalse(quota.record_policy_event(task, attempt, event))
            self.assertEqual(task['policy_hold']['generation'], hold['generation'])

class QuotaProposalCliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(Path(quota.__file__)), *map(str, args)],
                              text=True, capture_output=True, check=False)

    def test_inventory_has_only_the_five_owner_variants(self):
        result = self.run_cli('inventory')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item['model']: item['effort'] for item in json.loads(result.stdout)['agy']}, quota.agy.VARIANTS)
        self.assertEqual(len(json.loads(result.stdout)['agy']), 5)

    def test_probe_and_selection_are_explicitly_non_authoritative(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'proposal.json'
            path.write_text(json.dumps({'candidates': ['codex', 'claude'], 'signals': {}}))
            result = self.run_cli('select', '--input', path, '--now', '100')
            self.assertEqual(result.returncode, 0, result.stderr)
            proposal = json.loads(result.stdout)
            self.assertEqual(proposal['authority'], 'proposal_only')
            self.assertEqual(proposal['result']['launch_basis'], 'preferred_unknown')
            result = self.run_cli('probe', '--kind', 'agy', '--input', path, '--now', '100')
            self.assertEqual(json.loads(result.stdout)['result']['status'], 'unknown')
            path.write_text(json.dumps({'candidates': ['codex', 'codex'], 'signals': {}}))
            self.assertNotEqual(self.run_cli('select', '--input', path, '--now', '100').returncode, 0)

    def test_agy_model_cli_prints_resolved_cell(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            executable = directory / 'agy-binary'
            executable.write_bytes(b'synthetic agy fixture')
            executable.chmod(0o700)
            hydrogen, neon = directory / 'hydrogen.json', directory / 'neon.json'
            digest = write_agy_catalog(hydrogen, executable, ['gemini-4-hydrogen-medium', 'gemini-4-hydrogen-high'])
            write_agy_catalog(neon, executable, ['gemini-4-neon-high', 'gemini-4-neon-xhigh'])
            result = self.run_cli('agy-model', '--work-type', 'Operations, infrastructure changes', '--catalog', hydrogen)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                'authority': 'proposal_only', 'model': 'gemini-4-hydrogen-high', 'effort': 'high', 'alternative_index': 0,
                'alternatives': [{'model': 'gemini-4-hydrogen-high', 'effort': 'high'}], 'catalog_sha256': digest})
            failed = self.run_cli('agy-model', '--work-type', 'Small edits, extraction', '--failed-check', '--catalog', hydrogen)
            self.assertEqual(json.loads(failed.stdout)['model'], 'gemini-4-hydrogen-high', failed.stderr)
            documents = self.run_cli('agy-model', '--work-type', 'Documents, PRDs', '--catalog', hydrogen)
            self.assertEqual(documents.returncode, 0, documents.stderr)
            self.assertEqual(json.loads(documents.stdout), {
                'authority': 'proposal_only', 'model': 'gemini-4-hydrogen-high', 'effort': 'high', 'alternative_index': 1,
                'alternatives': [{'model': 'gemini-4-neon-high', 'effort': 'high'},
                                 {'model': 'gemini-4-hydrogen-high', 'effort': 'high'}], 'catalog_sha256': digest})
            for work, stage, model, index in (('Documents, PRDs', None, 'gemini-4-neon-high', 0),
                                              ('Implementation, exacting', None, 'gemini-4-neon-xhigh', 0),
                                              ('Implementation, ambiguous, multi-file or migration', 'plan',
                                               'gemini-4-neon-xhigh', 0)):
                stage_args = ['--stage', stage] if stage else []
                result = self.run_cli('agy-model', '--work-type', work, *stage_args, '--catalog', neon)
                with self.subTest(work=work):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((json.loads(result.stdout)['model'], json.loads(result.stdout)['alternative_index']),
                                     (model, index))
            only_high = directory / 'neon-high.json'
            write_agy_catalog(only_high, executable, ['gemini-4-neon-high', 'gemini-4-hydrogen-high'])
            exacting = json.loads(self.run_cli('agy-model', '--work-type', 'Implementation, exacting',
                                               '--catalog', only_high).stdout)
            self.assertEqual((exacting['model'], exacting['effort'], exacting['alternative_index']),
                             ('gemini-4-neon-high', 'high', 1))
            refused = self.run_cli('agy-model', '--work-type', 'Operations, infrastructure changes', '--catalog', neon)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn('agy catalog lists none of the row alternatives: gemini-4-hydrogen-high/high', refused.stderr)
            self.assertEqual(refused.stdout, '')
            for argv in (['--work-type', 'CoS itself', '--catalog', hydrogen],
                         ['--work-type', 'Research, many sources', '--catalog', hydrogen],
                         ['--work-type', 'Documents, PRDs', '--catalog', 'relative.json']):
                with self.subTest(argv=argv):
                    self.assertNotEqual(self.run_cli('agy-model', *argv).returncode, 0)


class AgyAlternativeBoardTest(unittest.TestCase):
    def test_board_shows_the_resolved_agy_alternative_only(self):
        from test_board import BOARD, Fixture, RUBY
        if RUBY is None:
            self.skipTest('ruby is unavailable')
        alternatives = [{'model': 'gemini-4-neon-high', 'effort': 'high'}, {'model': 'gemini-4-hydrogen-high', 'effort': 'high'}]
        cells = {'resolved': {'model': 'gemini-4-hydrogen-high', 'effort': 'high', 'profile_isolated': False,
                              'alternatives': alternatives, 'alternative_index': 1},
                 'single': {'model': 'gemini-4-hydrogen-high', 'effort': 'high', 'profile_isolated': False}}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'state'
            fixture = Fixture(root)
            for number, (name, cell) in enumerate(cells.items(), 1):
                fixture.task(number, name, 'needs-user', kind='agy', quota_selection={
                    'context': {'row': {'default': 'agy', 'cells': {'agy': cell}}},
                    'decision': {'outcome': {'selected': 'agy', 'launch_basis': 'preferred_unknown', 'skipped': []}}})
            output = subprocess.run([RUBY, str(BOARD), '--no-gh', '--state-dir', str(root), '--dump-json'],
                                    check=True, capture_output=True, text=True).stdout
            facts = {row['topic']: {fact['label']: fact['value'] for fact in row['facts']}
                     for row in json.loads(output)['needs_you']}
        self.assertEqual(facts['Topic resolved'].get('Quota agy model'), 'gemini-4-hydrogen-high / high, alternative_index 1')
        self.assertNotIn('Quota agy model', facts['Topic single'])


class NativePolicyTest(unittest.TestCase):
    def row(self, **values):
        return {'type': 'user', 'message': {'content': [{'type': 'tool_result',
                'tool_use_id': 'synthetic', 'is_error': True}]}, **values}

    def test_interactive_claude_policy_classification_uses_semantic_source(self):
        self.assertEqual(quota.claude_policy(self.row(toolDenialKind='permission-rule')), 'policy_rejected')
        self.assertEqual(quota.claude_policy(self.row(permissionDecision={'decision': 'reject', 'source': 'user_reject'})), 'policy_rejected')
        self.assertEqual(quota.claude_policy(self.row(permissionDecision={'decision': 'reject', 'source': 'hook', 'reasonCode': 'hook:PreToolUse'})), 'policy_rejected')
        self.assertEqual(quota.claude_policy(self.row(permissionDecision={'decision': 'reject', 'source': 'invalid_input'})), 'technical_outcome')
        self.assertEqual(quota.claude_policy(self.row(toolDenialKind='automode-unavailable')), 'technical_outcome')
        self.assertEqual(quota.claude_policy(self.row(toolDenialKind='interrupted')), 'interrupted')
        self.assertEqual(quota.claude_policy(self.row(permissionDecision={'decision': 'accept', 'source': 'config'})), 'not_policy_event')
        self.assertEqual(quota.claude_policy(self.row()), 'not_policy_event')
        self.assertEqual(quota.claude_policy(self.row(toolDenialKind='permission-rule', permissionDecision={'decision': 'accept'})), 'policy_unclassified')
        self.assertEqual(quota.claude_policy(self.row(toolDenialKind='permission-rule', permissionDecision={
            'decision': 'reject', 'reasonCode': 'classifier:auto-mode:unavailable'})), 'policy_unclassified')
        self.assertEqual(quota.claude_policy(self.row(toolDenialKind='interrupted', permissionDecision={
            'decision': 'reject', 'source': 'user_reject'})), 'policy_unclassified')
        self.assertEqual(quota.claude_policy(self.row(toolDenialKind='new-enum')), 'policy_unclassified')


class NativeInstallTest(unittest.TestCase):
    def test_install_tree_requires_safe_owner_modes_and_private_group(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'installs'
            binary = root / 'package' / 'bin' / 'codex'
            binary.parent.mkdir(parents=True, mode=0o700)
            root.chmod(0o700)
            (root / 'package').chmod(0o700)
            binary.write_bytes(b'synthetic executable; never launched')
            binary.chmod(0o700)
            private = types.SimpleNamespace(gr_name='fixture-user', gr_mem=[])
            with patch.object(tasks.placement.pwd, 'getpwuid', return_value=types.SimpleNamespace(pw_name='fixture-user')), \
                 patch.object(tasks.placement.grp, 'getgrgid', return_value=private):
                self.assertEqual(tasks.placement.validate_install_tree(root, binary), binary)
                binary.chmod(0o775)
                self.assertEqual(tasks.placement.validate_install_tree(root, binary), binary)
                binary.chmod(0o777)
                with self.assertRaisesRegex(ValueError, 'codex.*0777'):
                    tasks.placement.validate_install_tree(root, binary)
                binary.chmod(0o775)
                with patch.object(tasks.placement.grp, 'getgrgid', return_value=types.SimpleNamespace(
                        gr_name='fixture-user', gr_mem=['other-user'])):
                    with self.assertRaisesRegex(ValueError, 'codex.*0775'):
                        tasks.placement.validate_install_tree(root, binary)
                with patch.object(tasks.placement.grp, 'getgrgid', return_value=types.SimpleNamespace(
                        gr_name='other-group', gr_mem=[])):
                    with self.assertRaisesRegex(ValueError, 'codex.*0775'):
                        tasks.placement.validate_install_tree(root, binary)
                real_stat = os.stat
                def changed(path, *args, **kwargs):
                    info = real_stat(path, *args, **kwargs)
                    if Path(path) == binary and kwargs.get('follow_symlinks') is False:
                        return types.SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1,
                                                     st_gid=info.st_gid)
                    return info
                with patch.object(tasks.placement.os, 'stat', side_effect=changed), \
                        patch.object(tasks.placement.os, 'lstat', side_effect=lambda path: changed(path, follow_symlinks=False)):
                    with self.assertRaisesRegex(ValueError, 'codex.*0775'):
                        tasks.placement.validate_install_tree(root, binary)
                def foreign_group(path, *args, **kwargs):
                    info = real_stat(path, *args, **kwargs)
                    if Path(path) == binary and kwargs.get('follow_symlinks') is False:
                        return types.SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid,
                                                     st_gid=info.st_gid + 1)
                    return info
                with patch.object(tasks.placement.os, 'stat', side_effect=foreign_group), \
                        patch.object(tasks.placement.os, 'lstat', side_effect=lambda path: foreign_group(path, follow_symlinks=False)):
                    with self.assertRaisesRegex(ValueError, 'codex.*0775'):
                        tasks.placement.validate_install_tree(root, binary)
                parent = root / 'package'
                parent.chmod(0o777)
                with self.assertRaisesRegex(ValueError, 'package.*0777'):
                    tasks.placement.validate_install_tree(root, binary)
                parent.chmod(0o700)
                other = Path(temporary) / 'outside'
                other.write_bytes(b'fixture')
                link = root / 'escape'
                link.symlink_to(other)
                with self.assertRaisesRegex(ValueError, 'escapes mise installs'):
                    tasks.placement.validate_install_tree(root, link)

    def test_installer_metadata_derives_native_binary_and_rejects_substitution(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            installs = home / '.local/share/mise/installs'
            package = installs / 'node/fixture/lib/node_modules/@openai/codex'
            launcher = package / 'bin/codex.js'
            platform_package = package / 'node_modules/@openai/codex-linux-x64'
            binary = platform_package / 'vendor/x86_64-unknown-linux-musl/bin/codex'
            launcher.parent.mkdir(parents=True)
            binary.parent.mkdir(parents=True)
            for path in [installs, *[p for p in binary.parents if p.is_relative_to(installs)]]:
                path.chmod(0o700)
            launcher.write_text('// native launcher fixture; not executed\n')
            binary.write_bytes(b'native fixture; not executed')
            binary.chmod(0o700)
            mise = home / '.local/bin/mise'
            mise.parent.mkdir(parents=True)
            mise.parent.chmod(0o700)
            mise.write_text('#!/bin/sh\nprintf "%s\\n" ' + shlex.quote(str(launcher)) + '\n')
            mise.chmod(0o700)
            key = '@openai/codex-linux-x64'
            package_doc = {'name': '@openai/codex', 'version': '1.2.3', 'bin': {'codex': 'bin/codex.js'},
                           'optionalDependencies': {key: 'npm:@openai/codex@1.2.3-linux-x64'}}
            platform_doc = {'name': '@openai/codex', 'version': '1.2.3-linux-x64', 'os': ['linux'], 'cpu': ['x64']}
            def write():
                (package / 'package.json').write_text(json.dumps(package_doc))
                (platform_package / 'package.json').write_text(json.dumps(platform_doc))
            write()
            with patch.object(tasks.placement.platform, 'machine', return_value='x86_64'):
                with patch.object(tasks.placement.subprocess, 'run') as process:
                    with self.assertRaisesRegex(ValueError, 'deadline exceeded'):
                        tasks.placement.inspect_installed_codex(home, deadline=0)
                    process.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'deadline exceeded'):
                    tasks.placement.native_executable_stat(binary, deadline=0)
                evidence = tasks.placement.inspect_installed_codex(home)
                self.assertEqual(evidence['native_executable'], str(binary))
                binary_stat = binary.stat()
                self.assertEqual(evidence['native_executable_stat'],
                                 {'device': binary_stat.st_dev, 'inode': binary_stat.st_ino,
                                  'size': binary_stat.st_size, 'mtime_ns': binary_stat.st_mtime_ns})
                self.assertEqual((evidence['launcher_version'], evidence['platform_version']),
                                 ('1.2.3', '1.2.3-linux-x64'))
                with patch.object(tasks.Path, 'home', return_value=home):
                    self.assertTrue(tasks.placement.verify_installed_codex_executable(binary))
                    self.assertFalse(tasks.placement.verify_installed_codex_executable(home / 'codex'))
                binary.write_bytes(b'changed native fixture')
                self.assertNotEqual(tasks.placement.inspect_installed_codex(home)['native_executable_stat'],
                                    evidence['native_executable_stat'])
                for bad in ('^1.2.3', None, 'npm:@openai/codex@2.0.0-linux-x64'):
                    if bad is None:
                        package_doc['optionalDependencies'].pop(key, None)
                    else:
                        package_doc['optionalDependencies'][key] = bad
                    write()
                    with self.subTest(alias=bad), self.assertRaisesRegex(ValueError, 'unsupported_codex_installation'):
                        tasks.placement.inspect_installed_codex(home)
                platform_doc['version'] = '2.0.0-linux-x64'
                write()
                with self.assertRaisesRegex(ValueError, 'unsupported_codex_installation'):
                    tasks.placement.inspect_installed_codex(home)
                platform_doc['version'] = '1.2.3-linux-x64'
                package_doc['optionalDependencies'][key] = 'npm:@openai/codex@1.2.3-linux-x64'
                for field, bad in [('name', '@openai/foreign'), ('version', '1.2.4-linux-x64')]:
                    original = platform_doc[field]
                    platform_doc[field] = bad
                    write()
                    with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'unsupported_codex_installation'):
                        tasks.placement.inspect_installed_codex(home)
                    platform_doc[field] = original
                write()
                package_json = platform_package / 'package.json'
                package_json.unlink()
                with self.assertRaisesRegex(ValueError, 'unsupported_codex_installation'):
                    tasks.placement.inspect_installed_codex(home)
                write()
                backup = platform_package.with_name('codex-linux-x64-backup')
                platform_package.rename(backup)
                foreign_package = home / 'outside-package'
                shutil.copytree(backup, foreign_package)
                platform_package.symlink_to(foreign_package, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, 'platform package escapes'):
                    tasks.placement.inspect_installed_codex(home)
                platform_package.unlink()
                backup.rename(platform_package)
                outside = home / 'outside-codex'
                outside.write_bytes(b'foreign')
                binary.unlink()
                binary.symlink_to(outside)
                with self.assertRaisesRegex(ValueError, 'escapes mise installs'):
                    tasks.placement.inspect_installed_codex(home)


class LineageGateTest(unittest.TestCase):
    def test_approval_rejection_prevents_provider_fallback(self):
        task = {'policy_hold': {'state': 'active', 'harness': 'codex', 'source': 'exclusion_violation'}}
        for harness in ('codex', 'claude', 'agy'):
            self.assertEqual(quota.dispatch_gate(task, harness, 100), 'exclusion_violation_needs_owner')
        task['policy_hold']['source'] = 'native_policy'
        self.assertIsNone(quota.dispatch_gate(task, 'codex', 100))
        self.assertEqual(quota.dispatch_gate(task, 'claude', 100), 'policy_hold')

    def test_unanswered_episode_blocks_all_until_same_harness_reset(self):
        task = {'quota_episode': {'state': 'post_start_owner_pending', 'harness': 'codex', 'reset': 101}}
        for harness in ('codex', 'claude', 'agy'):
            self.assertEqual(quota.dispatch_gate(task, harness, 100), 'quota_episode_pending')
        self.assertIsNone(quota.dispatch_gate(task, 'codex', 101))
        self.assertEqual(quota.dispatch_gate(task, 'claude', 101), 'quota_episode_pending')
        task['quota_episode']['reset'] = None
        self.assertEqual(quota.dispatch_gate(task, 'codex', 200), 'quota_episode_pending')
        task['quota_episode']['inspection_cleared'] = True
        self.assertIsNone(quota.dispatch_gate(task, 'codex', 200))
        task['quota_episode']['state'] = 'question_delivery_pending'
        self.assertIsNone(quota.dispatch_gate(task, 'codex', 200))
        self.assertEqual(quota.dispatch_gate(task, 'claude', 200), 'quota_episode_pending')
        task['quota_episode']['inspection_cleared'] = False
        self.assertEqual(quota.dispatch_gate(task, 'codex', 200), 'quota_episode_pending')

    def test_only_explicit_scoped_grant_allows_claude_remainder(self):
        task = {'quota_episode': {'state': 'claude_remainder_pending', 'harness': 'codex'}}
        self.assertEqual(quota.dispatch_gate(task, 'claude', 100), 'quota_episode_pending')
        task['quota_episode'].update(generation=1, lineage_digest='lineage')
        task['quota_episode']['owner_grant'] = {'resolution': 'authorize_claude_remainder',
            'episode_generation': 1, 'decision_sha256': 'a' * 64, 'lineage_digest': 'lineage'}
        self.assertIsNone(quota.dispatch_gate(task, 'claude', 100))
        self.assertEqual(quota.dispatch_gate(task, 'codex', 100), 'quota_episode_pending')
        task['quota_episode']['owner_grant']['episode_generation'] = 2
        self.assertEqual(quota.dispatch_gate(task, 'claude', 100), 'quota_episode_pending')
        task['quota_episode']['owner_grant']['episode_generation'] = 1
        task['policy_hold'] = {'state': 'active', 'harness': 'codex', 'source': 'native_policy'}
        self.assertEqual(quota.dispatch_gate(task, 'claude', 100), 'policy_hold')


class CoverageTest(unittest.TestCase):
    def test_codex_agy_policy_coverage_is_never_clear_by_absence(self):
        for harness in ('codex', 'agy'):
            self.assertEqual(quota.coverage_for(harness, started=True, manifest_complete=True, settled=True), 'coverage_unverified')
            self.assertEqual(quota.coverage_for(harness, started=False), 'coverage_pending')

    def test_claude_coverage_requires_settled_complete_manifest(self):
        self.assertEqual(quota.coverage_for('claude', started=True, manifest_complete=True, settled=True), 'coverage_clear')
        for complete, settled in ((False, True), (True, False)):
            self.assertEqual(quota.coverage_for('claude', started=True, manifest_complete=complete, settled=settled), 'coverage_pending')
        self.assertEqual(quota.coverage_for('claude', started=True, manifest_complete=True, settled=True,
                                            events=['policy_rejected']), 'coverage_unverified')
        self.assertEqual(quota.coverage_for('claude', started=True, manifest_complete=True, settled=True,
                                            events=['unknown_new_enum']), 'coverage_unverified')


class StatusTransportTest(unittest.TestCase):
    def test_no_generation_probe_and_fixed_neutral_status_context(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'codex-home'
            home.mkdir(mode=0o700)
            real_popen = subprocess.Popen
            seen = []
            program = ("import json,sys; r=[json.loads(x) for x in sys.stdin]; "
                       "assert [x['method'] for x in r]==['initialize','initialized','account/rateLimits/read']; "
                       "print(json.dumps({'id':1,'result':{}}),flush=True); "
                       "print(json.dumps({'id':2,'result':{'ordinaryUsageAllowed':True}}),flush=True)")
            def fake_popen(argv, **kwargs):
                seen.append((argv, kwargs['cwd'], kwargs['env']['CODEX_HOME'], dict(kwargs['env'])))
                return real_popen([sys.executable, '-c', program], **kwargs)
            with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture', 'CODEX_API_KEY': 'fixture'}), \
                 patch.object(quota.subprocess, 'Popen', side_effect=fake_popen), \
                 patch.object(quota, 'verify_codex_rpc_process', return_value={'pid': 1}):
                result, raw = quota.codex_status_rpc(root, home, '/fixture/codex', {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0})
            self.assertEqual(result['status'], 'received')
            self.assertEqual(json.loads(raw)['id'], 2)
            self.assertEqual(seen[0][0], ['codex', 'app-server', '--stdio'])
            self.assertEqual(seen[0][2], str(home))
            self.assertNotIn('OPENAI_API_KEY', seen[0][3])
            self.assertNotIn('CODEX_API_KEY', seen[0][3])
            self.assertTrue(Path(seen[0][1]).is_relative_to(root))
            self.assertNotEqual(Path(seen[0][1]), root)
            self.assertFalse(Path(seen[0][1]).exists())

    def test_signal_scope_identity_and_binary_must_match(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'home'
            home.mkdir(mode=0o700)
            real_popen = subprocess.Popen
            program = ("import json,sys; list(sys.stdin); "
                       "print(json.dumps({'id':1,'result':{}}),flush=True); "
                       "print(json.dumps({'id':2,'result':{}}),flush=True)")
            def fake_popen(argv, **kwargs):
                return real_popen([sys.executable, '-c', program], **kwargs)
            with patch.object(quota.subprocess, 'Popen', side_effect=fake_popen), \
                 patch.object(quota, 'verify_codex_rpc_process', side_effect=[{'pid': 1}, {'pid': 2}]):
                result, raw = quota.codex_status_rpc(root, home, '/fixture/codex', {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0})
            self.assertEqual(result['reason'], 'rpc_executable_unverified')
            self.assertIsNone(raw)

    def test_unexpected_server_method_cannot_authorize_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'home'
            home.mkdir(mode=0o700)
            real_popen = subprocess.Popen
            program = ("import json,sys; list(sys.stdin); "
                       "print(json.dumps({'id':1,'result':{}}),flush=True); "
                       "print(json.dumps({'method':'turn/start','id':42}),flush=True); "
                       "print(json.dumps({'id':2,'result':{}}),flush=True)")
            def fake_popen(argv, **kwargs):
                return real_popen([sys.executable, '-c', program], **kwargs)
            with patch.object(quota.subprocess, 'Popen', side_effect=fake_popen), \
                 patch.object(quota, 'verify_codex_rpc_process', return_value={'pid': 1}):
                result, raw = quota.codex_status_rpc(root, home, '/fixture/codex', {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0})
            self.assertEqual(result['reason'], 'rpc_unexpected_method')
            self.assertIsNone(raw)

    def test_unknown_or_boolean_response_id_cannot_authorize_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'home'
            home.mkdir(mode=0o700)
            real_popen = subprocess.Popen
            for foreign_id in (99, True, None):
                program = ("import json,sys; list(sys.stdin); "
                           f"print(json.dumps({{'id': {foreign_id!r}, 'result': {{}}}}),flush=True); "
                           "print(json.dumps({'id':2,'result':{}}),flush=True)")
                def fake_popen(argv, **kwargs):
                    return real_popen([sys.executable, '-c', program], **kwargs)
                with patch.object(quota.subprocess, 'Popen', side_effect=fake_popen), \
                     patch.object(quota, 'verify_codex_rpc_process', return_value={'pid': 1}):
                    result, raw = quota.codex_status_rpc(root, home, '/fixture/codex', {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0})
                self.assertEqual(result['reason'], 'rpc_invalid_response_id')
                self.assertIsNone(raw)

    def test_hung_codex_rpc_releases_ledger_lock_within_deadline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / 'home'
            home.mkdir(mode=0o700)
            real_popen = subprocess.Popen
            children = []
            def fake_popen(argv, **kwargs):
                self.assertEqual(argv, ['codex', 'app-server', '--stdio'])
                child = real_popen([sys.executable, '-c', 'import time; time.sleep(300)'], **kwargs)
                children.append(child)
                return child
            with patch.object(quota.subprocess, 'Popen', side_effect=fake_popen), \
                 patch.object(quota.selectors.DefaultSelector, 'select', return_value=[]) as select_mock:
                result, raw = quota.codex_status_rpc(root, home, '/fixture/codex', {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0})
            self.assertLessEqual(select_mock.call_args.args[0], 13)
            self.assertEqual(result['reason'], 'rpc_timeout_or_closed')
            self.assertIsNone(raw)
            self.assertIsNotNone(children[0].returncode)
            with self.assertRaises(ProcessLookupError):
                os.kill(children[0].pid, 0)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ['home'])

    def test_live_rpc_process_verifier_checks_own_executable_without_model_cli(self):
        # A user-owned copy of `sleep` stands in for the native binary (CI interpreters are root-owned).
        import shutil
        directory = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, directory, True)
        executable = str(directory / 'native-sleep')
        owned_native_copy(executable)
        child = subprocess.Popen([executable, '60'])
        self.addCleanup(child.wait)
        self.addCleanup(child.terminate)
        time.sleep(.05)
        expected_stat = quota.executable_stat(executable)
        proof = quota.verify_native_process(child.pid, executable, expected_stat)
        self.assertEqual(proof['pid'], child.pid)
        if quota.procid.darwin():
            # The codex status RPC stays refused on macOS until codex is live-verified there.
            with self.assertRaisesRegex(ValueError, 'refused on macOS'):
                quota.verify_codex_rpc_process(child.pid, executable, expected_stat)
        else:
            self.assertEqual(quota.verify_codex_rpc_process(child.pid, executable, expected_stat), proof)
        with self.assertRaises(ValueError):
            quota.verify_native_process(os.getpid(), executable, {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0})
        real_stat = os.stat
        def replaced(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if str(path) == executable and kwargs.get('follow_symlinks') is False:
                return types.SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1,
                                             st_size=info.st_size, st_mtime_ns=info.st_mtime_ns)
            return info
        with patch.object(quota.os, 'stat', side_effect=replaced):
            with self.assertRaisesRegex(ValueError, 'path changed'):
                quota.executable_stat(executable)

    def test_status_rpc_rejects_group_writable_ancestor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parent = root / 'shared'
            parent.mkdir(mode=0o777)
            parent.chmod(0o777)
            child = parent / 'private'
            child.mkdir(mode=0o700)
            with self.assertRaisesRegex(ValueError, 'group/world writable'):
                quota.codex_status_rpc(child, child, '/fixture/codex', {'device': 0, 'inode': 0, 'size': 0, 'mtime_ns': 0})


class QuotaDecisionTest(unittest.TestCase):
    def test_release_with_unresolved_operation_can_exclude_whole_rejected_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'continuation.json'
            rejected = 'delete protected.txt; run independent unit tests'
            exclusions = [{'category': 'unresolved', 'digest': 'a' * 64}]
            expected = {'task': '0011223344556677', 'target': 'codex', 'owner_epoch': 'b' * 64,
                        'lineage_digest': 'c' * 64, 'hold_generation': 1, 'episode_generation': None}
            doc = {'schema': 'continuation-plan-v1', **expected, 'exclusions_digest': quota.exclusion_digest(exclusions),
                   'excluded_digests': ['a' * 64], 'excluded_refs': [], 'requested_refs': [],
                   'allowed_remaining_work': 'run independent unit tests', 'exclusion_mode': 'whole_rejected_request',
                   'rejected_turn_sha256': hashlib.sha256(rejected.encode()).hexdigest(), 'excluded_scope': 'delete protected.txt'}
            def check(document, source=rejected):
                raw = json.dumps(document).encode()
                path.write_bytes(raw)
                return quota.continuation_plan(path, hashlib.sha256(raw).hexdigest(), expected, exclusions, source)
            result = check(doc)
            self.assertEqual(result['exclusion_mode'], 'whole_rejected_request')
            self.assertEqual(result['target'], 'codex')
            with self.assertRaisesRegex(ValueError, 'no_permitted_remainder'):
                check(dict(doc, allowed_remaining_work=''))
            for changed in (dict(doc, allowed_remaining_work=rejected), dict(doc, allowed_remaining_work='delete protected.txt again'),
                            dict(doc, excluded_scope='unrelated'), dict(doc, exclusions_digest='0' * 64),
                            dict(doc, rejected_turn_sha256='0' * 64), dict(doc, target='agy')):
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    check(changed)
            with self.assertRaisesRegex(ValueError, 'exclusion_scope_unavailable'):
                check(doc, source=None)
            oversized = 'x' * (1024 * 1024 + 1)
            too_large = dict(doc, rejected_turn_sha256=hashlib.sha256(oversized.encode()).hexdigest(), excluded_scope='x')
            with self.assertRaisesRegex(ValueError, 'exclusion_scope_unavailable'):
                check(too_large, source=oversized)

    def test_continuation_cannot_replay_an_operation_reference(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'continuation.json'
            exclusions = [{'category': 'command', 'digest': 'a' * 64, 'operation_ref': 'tool-1'}]
            expected = {'task': '0011223344556677', 'target': 'codex', 'owner_epoch': 'b' * 64,
                        'lineage_digest': 'c' * 64, 'hold_generation': 1, 'episode_generation': None}
            doc = {'schema': 'continuation-plan-v1', **expected, 'exclusions_digest': quota.exclusion_digest(exclusions),
                   'excluded_digests': ['a' * 64], 'excluded_refs': ['tool-1'], 'requested_refs': [],
                   'allowed_remaining_work': 'run tests', 'exclusion_mode': 'operation_exclusions',
                   'rejected_turn_sha256': hashlib.sha256(b'rejected turn').hexdigest(), 'excluded_scope': None}
            def check():
                raw = json.dumps(doc).encode()
                path.write_bytes(raw)
                return quota.continuation_plan(path, hashlib.sha256(raw).hexdigest(), expected, exclusions, 'rejected turn')
            self.assertEqual(check()['target'], 'codex')
            doc['allowed_remaining_work'] = ''
            with self.assertRaisesRegex(ValueError, 'no_permitted_remainder'):
                check()
            doc['allowed_remaining_work'] = 'rejected turn'
            with self.assertRaisesRegex(ValueError, 'cannot replay the rejected turn'):
                check()
            doc['allowed_remaining_work'] = 'run tests'
            doc['requested_refs'] = ['tool-1']
            with self.assertRaisesRegex(ValueError, 'avoid rejected operation'):
                check()

    def test_poststart_codex_agy_exhaustion_asks_once_and_has_all_exits(self):
        question = quota.interruption_question('agy', reset=None, exclusions=[{'digest': 'excluded'}],
                                               remainder='残った検証', unverified=True, hold_generation=2)
        self.assertEqual(question['authority'], 'question_intent_only')
        self.assertEqual(set(question['answer_by_choice']), {'wait_same', 'authorize_claude_remainder', 'stop', 'defer'})
        self.assertEqual(question['options'], ['wait_same', 'authorize_claude_remainder'])
        self.assertEqual(question['recommended'], 'wait_same')
        self.assertEqual(question['free_text_resolutions'], ['stop', 'defer'])
        for text in ('未検証', '不明', 'excluded', '残った検証', '推奨・既定', 'generation: 2'):
            self.assertIn(text, question['question'])
        confirmed = quota.interruption_question('codex', reset=100, exclusions=[], remainder='remaining',
                                                unverified=False, hold_generation=None)
        self.assertIn('1970-01-01T00:01:40+00:00', confirmed['question'])
        with self.assertRaises(ValueError):
            quota.interruption_question('agy', reset=123, exclusions=[], remainder='remaining',
                                        unverified=False, hold_generation=None)
        with self.assertRaises(ValueError):
            quota.interruption_question('claude', reset=123, exclusions=[], remainder='remaining',
                                        unverified=False, hold_generation=None)
        with self.assertRaises(ValueError):
            quota.interruption_question('codex', reset=None, exclusions=[], remainder='remaining',
                                        unverified=False, hold_generation=None)
    def decision(self):
        return {'kind': 'owner decision via question tool', 'task': '0011223344556677',
                'request': 'synthetic-request.json', 'verified_by_front': 'verified fixture',
                'question': 'Wait or authorize remainder?', 'answer': 'Wait on the same harness',
                'granted': {'remainder_digest': 'a' * 64, 'exclusions_digest': 'e' * 64},
                'asked_by': 'controller', 'at': '2026-11-30T10:00:00Z',
                'episode': {'harness': 'codex', 'generation': 1, 'owner_epoch': 'c' * 64},
                'lineage': {'digest': 'b' * 64}, 'choice': 'wait_same'}

    def expected(self):
        return {'task': '0011223344556677', 'harness': 'codex', 'generation': 1,
                'owner_epoch': 'c' * 64, 'lineage_digest': 'b' * 64, 'remainder_digest': 'a' * 64,
                'exclusions_digest': 'e' * 64, 'request': 'synthetic-request.json', 'question': 'Wait or authorize remainder?',
                'asked_by': 'controller', 'answer_by_choice': {'wait_same': 'Wait on the same harness',
                   'authorize_claude_remainder': 'Authorize Claude remainder', 'stop': 'Stop', 'defer': 'Defer'}}

    def check(self, root, doc, expected=None, pointer='/answer', digest=None):
        path = root / 'decision.json'
        raw = json.dumps(doc).encode()
        path.write_bytes(raw)
        return quota.read_quota_decision(path, digest or hashlib.sha256(raw).hexdigest(), pointer,
                                         self.expected() if expected is None else expected)

    def test_decision_binds_question_answer_episode_lineage_and_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertEqual(self.check(root, self.decision())['choice'], 'wait_same')
            foreign_request = dict(self.decision(), request='other-request.json')
            with self.assertRaisesRegex(ValueError, 'question or front controller'):
                self.check(root, foreign_request)
            deferred = dict(self.decision(), choice='defer', answer='今日はここで保留')
            self.assertEqual(self.check(root, deferred)['choice'], 'defer')
            for field in ('task', 'harness', 'generation', 'owner_epoch', 'lineage_digest',
                          'remainder_digest', 'exclusions_digest'):
                expected = self.expected()
                expected[field] = {'task': 'ffeeddccbbaa9988', 'harness': 'agy', 'generation': 2,
                                   'owner_epoch': 'd' * 64, 'lineage_digest': 'c' * 64,
                                   'remainder_digest': 'c' * 64, 'exclusions_digest': 'c' * 64}[field]
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self.check(root, self.decision(), expected)
            with self.assertRaises(ValueError): self.check(root, self.decision(), pointer='/question')
            with self.assertRaises(ValueError): self.check(root, self.decision(), digest='0' * 64)
            changed = self.decision(); changed['choice'] = 'authorize_claude_remainder'
            with self.assertRaises(ValueError): self.check(root, changed)
            changed = self.decision(); changed['question'] = 'Another question?'
            with self.assertRaises(ValueError): self.check(root, changed)
            changed = self.decision(); changed['asked_by'] = 'other controller'
            with self.assertRaises(ValueError): self.check(root, changed)
            changed = self.decision(); changed['kind'] = 'controller note'
            with self.assertRaises(ValueError): self.check(root, changed)


class OwnerRequestTest(unittest.TestCase):
    def test_request_receipt_uses_obtainable_sources_and_active_hold_duplicates(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, receipt_path = root / 'source.jsonl', root / 'request.json'
            user = {'type': 'user', 'message': {'role': 'user', 'content': 'fixture'}}
            source.write_text(json.dumps(user) + '\n')
            receipt = {'schema': 'owner-request-v1', 'controller_owner': 'controller',
                       'request_key': 'request-1', 'action_id': 'action-1', 'source_kind': 'native-user',
                       'source_path': str(source), 'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                       'source_locator': {'line': 1}}
            def write(): receipt_path.write_text(json.dumps(receipt))
            write()
            self.assertEqual(quota.owner_request(receipt_path, 'controller', 'action-1')['receipt']['request_key'], 'request-1')
            with self.assertRaises(ValueError): quota.owner_request(receipt_path, 'foreign', 'action-1')
            with self.assertRaises(ValueError): quota.owner_request(receipt_path, 'controller', 'action-2')
            source.write_text(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': 'changed'}}) + '\n')
            with self.assertRaisesRegex(ValueError, 'source hash changed'):
                quota.owner_request(receipt_path, 'controller', 'action-1')
            source.write_text(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': [
                {'type': 'tool_result', 'tool_use_id': 'fixture'}]}}) + '\n')
            with self.assertRaises(ValueError): quota.owner_request(receipt_path, 'controller', 'action-1')
            receipt['source_sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
            write()
            with self.assertRaisesRegex(ValueError, 'not a user record'):
                quota.owner_request(receipt_path, 'controller', 'action-1')
            source.write_text(json.dumps({'kind': 'owner decision via question tool', 'answer': 'yes'}))
            receipt.update(source_kind='question-tool', source_locator='/answer',
                           source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
            write()
            quota.owner_request(receipt_path, 'controller', 'action-1')
            receipt['source_locator'] = '/kind'
            write()
            with self.assertRaises(ValueError): quota.owner_request(receipt_path, 'controller', 'action-1')
            source.write_text('A frozen controller brief.')
            receipt.update(source_kind='controller-brief', source_locator='whole-file',
                           source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
            write()
            quota.owner_request(receipt_path, 'controller', 'action-1')


class LineageExecutionTest(unittest.TestCase):
    def test_verified_unused_shell_requires_matching_chained_allocation(self):
        origin = {'request_key': 'request-1', 'action_id': 'action-1', 'receipt_sha256': 'a' * 64}
        allocation, nonce, digest = 'c' * 32, 'd' * 16, 'e' * 64
        attempt = {'number': 1, 'nonce': nonce, 'placement': {'allocation_id': allocation},
                   'pane': 'p1', 'terminal_id': 't1'}
        task = {'id': 'one', 'quota_policy': 'auto-v1', 'origin': origin, 'attempts': [attempt]}
        common = {'task_id': 'one', 'request_key': 'request-1', 'action_id': 'action-1', 'attempt': 1, 'nonce': nonce}
        reserve = dict(common, kind='reserve')
        intent = dict(common, kind='allocation_intent', allocation_id=allocation)
        shell = dict(common, kind='allocated_shell', allocation_id=allocation, proof_sha256=digest)
        proof = {('one', 1): {'allocation_id': allocation, 'nonce': nonce, 'phase': 'shell',
                              'proof_sha256': digest, 'pane': 'p1', 'terminal_id': 't1'}}
        index = self.index([self.member('one'), reserve, intent, shell])
        self.assertTrue(quota.lineage_execution([task], 'request-1', 'action-1', index,
                                                verified_unstarted=proof)['no_prior_execution'])
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index)['no_prior_execution'])
        bad = dict(proof[('one', 1)], proof_sha256='f' * 64)
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index,
                         verified_unstarted={('one', 1): bad})['no_prior_execution'])
        attempt['placement']['allocation_id'] = 'f' * 32
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index,
                                                verified_unstarted=proof)['no_prior_execution'])

    def index(self, entries=()):
        return {'schema': 'lineage-execution-v1', 'request_key': 'request-1', 'action_id': 'action-1', 'entries': list(entries)}

    def member(self, task_id):
        return {'task_id': task_id, 'request_key': 'request-1', 'action_id': 'action-1',
                'kind': 'member', 'origin_receipt_sha256': 'a' * 64}

    def test_prior_execution_and_budget_survive_rerun(self):
        tasks_ = [{'id': 'first', 'quota_policy': 'auto-v1', 'origin': {'request_key': 'request-1', 'action_id': 'action-1', 'receipt_sha256': 'a' * 64},
                   'attempts': [{'number': 1, 'native_started': True}]},
                  {'id': 'second', 'origin': {'request_key': 'request-1', 'action_id': 'action-1', 'receipt_sha256': 'a' * 64}, 'attempts': []}]
        entry = {'task_id': 'first', 'request_key': 'request-1', 'action_id': 'action-1', 'kind': 'reserve', 'attempt': 1}
        entries = [self.member('first'), self.member('second'), entry]
        result = quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index(entries))
        self.assertEqual(result['spent_attempts'], 1)
        self.assertFalse(result['no_prior_execution'])
        tasks_[0]['attempts'][0].pop('native_started')
        self.assertTrue(quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index(entries))['no_prior_execution'])
        tasks_[0]['attempts'][0]['placement'] = {'state': 'creating'}
        self.assertFalse(quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index(entries))['no_prior_execution'])
        tasks_[0]['attempts'][0].pop('placement')
        tasks_[0]['attempts'][0]['session'] = 'native-session'
        self.assertFalse(quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index(entries))['no_prior_execution'])
        tasks_[0]['attempts'][0].pop('session')
        tasks_[0]['quota_policy'] = 'legacy'
        self.assertFalse(quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index(entries))['no_prior_execution'])
        tasks_[0]['quota_policy'] = 'auto-v1'
        for kind in ('start', 'helper_start', 'ambiguous_start'):
            event = dict(entry, kind=kind)
            self.assertFalse(quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index(entries + [event]))['no_prior_execution'])
        self.assertFalse(quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index())['no_prior_execution'])

    def test_legacy_settlement_never_satisfies_managed_reuse_or_zero_execution(self):
        """Controller amendment answer-2-legacy-settlement.md: legacy settles are attestation only."""
        legacy = {'attempt': 1, 'native_session': '63203c83-4313-414d-a39a-981ab955448c',
                  'no_background_work': True, 'evidence_class': tasks.placement.LEGACY_SETTLEMENT_CLASS}
        # Zero-execution: a settled legacy member (even without a session) is prior history.
        tasks_ = [{'id': 'first', 'quota_policy': 'legacy', 'worker_settled': True,
                   'origin': {'request_key': 'request-1', 'action_id': 'action-1', 'receipt_sha256': 'a' * 64},
                   'history': [{'settlement': dict(legacy, native_session=None)}],
                   'attempts': [{'number': 1}]},
                  {'id': 'second', 'quota_policy': 'auto-v1',
                   'origin': {'request_key': 'request-1', 'action_id': 'action-1', 'receipt_sha256': 'a' * 64},
                   'attempts': []}]
        entries = [self.member('first'), self.member('second'),
                   {'task_id': 'first', 'request_key': 'request-1', 'action_id': 'action-1', 'kind': 'reserve', 'attempt': 1}]
        result = quota.lineage_execution(tasks_, 'request-1', 'action-1', self.index(entries))
        self.assertFalse(result['no_prior_execution'])
        self.assertTrue(result['history_incomplete'])
        # Managed reuse: a native-started attempt with a legacy-class record is refused, even when
        # every other field looks like a managed record and the live stopped proof matches.
        scan = {'evidence_class': tasks.placement.SETTLEMENT_EVIDENCE_CLASS, 'attributed_live_pids': [],
                'counts': {'seen': 3, 'stat_readable': 3, 'cmdline_readable': 3, 'unreadable': 0, 'vanished': 0}}
        native_end = {'shell': {'pid': 1}, 'attribution_scan': scan}
        managed = {'id': 'third', 'quota_policy': 'auto-v1', 'state': 'needs-user',
                   'attempts': [{'number': 1, 'native_started': True}],
                   'history': [{'settlement': legacy}]}
        with patch.object(tasks.placement, 'verify_stopped_attempt', return_value=native_end):
            self.assertFalse(tasks.placement.verify_lineage_settled(Path('/nonexistent'), managed))
            forged = dict(legacy, native_end=native_end, attributed_live_pids=[], scan_counts=scan['counts'])
            managed['history'] = [{'settlement': forged}]
            self.assertFalse(tasks.placement.verify_lineage_settled(Path('/nonexistent'), managed))
            forged['evidence_class'] = tasks.placement.SETTLEMENT_EVIDENCE_CLASS
            self.assertTrue(tasks.placement.verify_lineage_settled(Path('/nonexistent'), managed))
        # The real legacy settle writes the f7fe2ec record plus the explicit legacy label.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = '63203c83-4313-414d-a39a-981ab955448c'
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'needs-user', 'contract': 'legacy',
                    'quota_policy': 'legacy', 'history': [],
                    'attempts': [{'number': 1, 'kind': 'claude', 'route': 'herdr1', 'pane': 'w1:p2', 'model': 'opus'}]}
            tasks.save_task(root, task)
            try:
                tasks.run(tasks.parser().parse_args(['settle', task['id'], '--owner', 'controller', '--note', 'stopped',
                                                     '--evidence', 'pane at shell', '--session-id', session]), root)
            except ValueError as error:
                self.fail('legacy settle lost its f7fe2ec contract: ' + str(error))
            record = tasks.read_task(root, task['id'])['history'][-1]['settlement']
            self.assertEqual(record, {'attempt': 1, 'native_session': session, 'no_background_work': True,
                                      'evidence_class': tasks.placement.LEGACY_SETTLEMENT_CLASS})

    def test_pruned_index_member_never_proves_zero_execution(self):
        entries = [{'task_id': 'missing', 'request_key': 'request-1', 'action_id': 'action-1',
                    'kind': 'reserve', 'attempt': 1}]
        current = [{'id': 'current', 'request_key': 'request-1', 'action_id': 'action-1', 'attempts': []}]
        result = quota.lineage_execution(current, 'request-1', 'action-1', self.index(entries))
        self.assertTrue(result['history_incomplete'])
        self.assertFalse(result['no_prior_execution'])
        self.assertEqual(result['spent_attempts'], 1)

    def test_index_recognizes_task_ledger_origin_shape(self):
        task = {'id': 'one', 'quota_policy': 'auto-v1', 'origin': {'request_key': 'request-1', 'action_id': 'action-1', 'receipt_sha256': 'a' * 64},
                'attempts': [{'number': 1, 'native_started': True}]}
        entry = {'task_id': 'one', 'request_key': 'request-1', 'action_id': 'action-1',
                 'kind': 'reserve', 'attempt': 1}
        result = quota.lineage_execution([task], 'request-1', 'action-1', self.index([self.member('one'), entry]))
        self.assertEqual(result['members'], ['one'])
        self.assertFalse(result['no_prior_execution'])
        self.assertFalse(result['history_incomplete'])

    def test_durable_index_requires_every_frozen_member_receipt(self):
        task = {'id': 'one', 'quota_policy': 'auto-v1', 'origin': {'request_key': 'request-1', 'action_id': 'action-1',
                                        'receipt_sha256': 'a' * 64}, 'attempts': []}
        member = {'task_id': 'one', 'request_key': 'request-1', 'action_id': 'action-1',
                  'kind': 'member', 'origin_receipt_sha256': 'a' * 64}
        index = dict(self.index([member]), schema='lineage-execution-v1')
        self.assertTrue(quota.lineage_execution([task], 'request-1', 'action-1', index)['no_prior_execution'])
        index['entries'] = []
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index)['no_prior_execution'])
        index['entries'] = [dict(member, origin_receipt_sha256='b' * 64)]
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index)['no_prior_execution'])
        index['entries'] = [member, member]
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index)['no_prior_execution'])
        task['attempts'] = [{'number': 1}]
        reserve = {'task_id': 'one', 'request_key': 'request-1', 'action_id': 'action-1', 'kind': 'reserve', 'attempt': 1}
        index['entries'] = [member, reserve, reserve]
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index)['no_prior_execution'])
        index['entries'] = [reserve, member]
        self.assertFalse(quota.lineage_execution([task], 'request-1', 'action-1', index)['no_prior_execution'])
        index.pop('schema')
        with self.assertRaisesRegex(ValueError, 'index is missing or foreign'):
            quota.lineage_execution([task], 'request-1', 'action-1', index)

    def test_pre_cutover_rerun_requires_validated_predecessor(self):
        old = {'id': 'old', 'pre_cutover': True, 'linear': {'child': 'ABC-123', 'parent': 'ABC-1'},
               'attempts': [{'number': 1, 'kind': 'codex'}]}
        with self.assertRaises(ValueError):
            quota.lineage_execution([old], 'request-1', 'action-1', self.index(), child='ABC-123')
        with self.assertRaises(ValueError):
            quota.lineage_execution([old], 'request-1', 'action-1', self.index(), child='ABC-123', predecessor='wrong')
        value = quota.lineage_execution([old], 'request-1', 'action-1', self.index(), child='ABC-123', predecessor='old')
        self.assertFalse(value['no_prior_execution'])
        self.assertEqual(value['spent_attempts'], 1)
        value = quota.lineage_execution([old], 'request-1', 'action-1', self.index(),
                                        child='ABC-124', parent='ABC-1', predecessor='old')
        self.assertEqual(value['spent_attempts'], 1)
        with self.assertRaises(ValueError):
            quota.lineage_execution([old], 'request-1', 'action-1', self.index(),
                                    child='ABC-124', parent='ABC-2', predecessor='old')
        old.pop('pre_cutover')
        with self.assertRaisesRegex(ValueError, 'pre-cutover predecessor'):
            quota.lineage_execution([old], 'request-1', 'action-1', self.index(), child='ABC-123')

    def test_uncertain_allocations_never_prove_no_prior_execution(self):
        base = {'task_id': 'one', 'request_key': 'request-1', 'action_id': 'action-1', 'kind': 'allocated_shell'}
        members = [{'id': 'one', 'origin': {'request_key': 'request-1', 'action_id': 'action-1', 'receipt_sha256': 'a' * 64}, 'attempts': []}]
        self.assertFalse(quota.lineage_execution(members, 'request-1', 'action-1', self.index([self.member('one'), base]))['no_prior_execution'])
        base['unused_verified'] = True
        self.assertFalse(quota.lineage_execution(members, 'request-1', 'action-1', self.index([self.member('one'), base]))['no_prior_execution'])
        base['kind'] = 'pruned_task'
        self.assertFalse(quota.lineage_execution(members, 'request-1', 'action-1', self.index([self.member('one'), base]))['no_prior_execution'])


class NewTaskOriginTest(unittest.TestCase):
    def test_codex_writer_uses_task_worktree_and_reader_has_scope_receipt(self):
        repo = self.root / 'read-scope'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        tracked = repo / 'tracked.txt'
        tracked.write_text('original')
        subprocess.run(['git', '-C', str(repo), 'add', 'tracked.txt'], check=True)
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c',
                        'user.email=fixture@sample.example', '-c', 'commit.gpgsign=false',
                        'commit', '-qm', 'fixture'], check=True)
        untracked = repo / 'owner.txt'
        untracked.write_text('before')
        before = tasks.placement.read_scope_snapshot(repo)
        self.assertEqual(tasks.placement.compare_read_scope(before, tasks.placement.read_scope_snapshot(repo))['status'], 'scope_clean')
        original_stat = untracked.stat()
        untracked.write_text('after!')
        os.utime(untracked, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        changed_same_metadata = tasks.placement.compare_read_scope(before, tasks.placement.read_scope_snapshot(repo))
        self.assertEqual(changed_same_metadata['changed_paths'], ['owner.txt'])
        tracked.write_text('changed externally')
        untracked.write_text('changed externally')
        after = tasks.placement.read_scope_snapshot(repo)
        result = tasks.placement.compare_read_scope(before, after)
        self.assertEqual(result['status'], 'scope_changed_unattributed')
        self.assertEqual(result['changed_paths'], ['owner.txt', 'tracked.txt'])
        self.assertEqual(tracked.read_text(), 'changed externally')
        self.assertEqual(untracked.read_text(), 'changed externally')
        task = tasks.run(self.args('--quota-policy', 'legacy', '--legacy-reason', 'fixture'), self.root)['task']
        task.update(contract='legacy', cwd=str(repo), state='reviewing')
        task['attempts'] = [{'number': 1, 'pane': 'fixture', 'kind': 'claude', 'execution_context': {
            'execution_cwd': str(repo), 'workspace_mode': 'repository_read', 'read_scope_before': before}}]
        tasks.save_task(self.root, task)
        accept = tasks.parser().parse_args(['update', task['id'], '--owner', 'controller', '--state', 'accepted',
                                           '--note', 'fixture', '--evidence', 'fixture'])
        task['attempts'][-1]['observed_remote_cwd'] = '/remote/checkout'
        tasks.save_task(self.root, task)
        with self.assertRaisesRegex(ValueError, 'unavailable on the remote execution host'):
            tasks.run(accept, self.root)
        task['attempts'][-1].pop('observed_remote_cwd')
        tasks.save_task(self.root, task)
        with self.assertRaisesRegex(ValueError, 'scope_changed_unattributed'):
            tasks.run(accept, self.root)
        saved = tasks.read_task(self.root, task['id'])
        self.assertEqual(saved['state'], 'reviewing')
        self.assertEqual(saved['attempts'][-1]['read_scope_result'], result)
        self.assertEqual(tracked.read_text(), 'changed externally')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        source = self.root / 'brief.txt'
        source.write_text('owner brief fixture')
        self.receipt = self.root / 'request.json'
        self.origin = {'schema': 'owner-request-v1', 'controller_owner': 'controller',
                       'request_key': 'request-1', 'action_id': 'action-1', 'source_kind': 'controller-brief',
                       'source_path': str(source), 'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                       'source_locator': 'whole-file'}
        self.receipt.write_text(json.dumps(self.origin))
        self.caller('herdr1')

    def caller(self, route):
        fake = patch.dict(os.environ, COS_STATE_DIR=str(self.root),
                          COS_CALLER_CONTEXT=fixture_caller(self.root, 'controller', route))
        fake.start()
        self.addCleanup(fake.stop)

    def args(self, *extra):
        return tasks.parser().parse_args(['new', '--owner', 'controller', '--topic', 'fixture',
            '--cwd', str(self.root), '--scope', 'fixture', '--acceptance', 'check',
            '--linear-waiver', 'fixture', '--quota-policy', 'auto-v1', '--owner-request-ref', str(self.receipt),
            '--action-id', 'action-1', '--workspace-mode', 'no_repository', *extra])

    def test_new_tasks_require_explicit_quota_policy_and_legacy_reason(self):
        import contextlib
        import io
        base = ['new', '--owner', 'controller', '--topic', 'fixture', '--cwd', str(self.root), '--scope', 'fixture',
                '--acceptance', 'check', '--linear-waiver', 'fixture', '--owner-request-ref', str(self.receipt),
                '--action-id', 'action-1', '--workspace-mode', 'no_repository']
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            tasks.parser().parse_args(base)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            tasks.parser().parse_args(base + ['--quota-policy', 'legacy', '--legacy-reason', ' '])
        with self.assertRaisesRegex(ValueError, 'requires a recorded reason'):
            tasks.run(tasks.parser().parse_args(base + ['--quota-policy', 'legacy']), self.root)
        with self.assertRaisesRegex(ValueError, 'valid only for legacy'):
            tasks.run(tasks.parser().parse_args(base + ['--quota-policy', 'auto-v1', '--legacy-reason', 'x']), self.root)
        self.assertEqual(len(tasks.ledger_tasks(self.root)), 0)
        task = tasks.run(tasks.parser().parse_args(base + ['--quota-policy', 'legacy', '--legacy-reason',
                                                           'historical controller routing']), self.root)['task']
        self.assertEqual((task['quota_policy'], task['legacy_reason']), ('legacy', 'historical controller routing'))
        self.assertEqual(task['origin']['action_id'], 'action-1')
        self.assertEqual(task['workspace_mode'], 'no_repository')
        # An old record without the new fields stays readable.
        old = dict(task, id='ffffffffffffffff')
        for key in ('quota_policy', 'legacy_reason', 'origin', 'workspace_mode'):
            old.pop(key)
        tasks.save_task(self.root, old)
        self.assertEqual(tasks.read_task(self.root, old['id'])['id'], old['id'])

    def test_quota_files_refuse_nonregular_oversized_and_replaced_inputs(self):
        task = tasks.run(self.args(), self.root)['task']
        directory = self.root / task['id']
        def register(path, digest):
            return tasks.run(tasks.parser().parse_args(['quota', task['id'], '--owner', 'controller',
                '--selection-file', str(path), '--selection-sha256', digest]), self.root)
        good = directory / 'selection.json'
        good.write_text('{}')
        digest = hashlib.sha256(b'{}').hexdigest()
        fifo = directory / 'fifo.json'
        os.mkfifo(fifo)
        folder = directory / 'folder.json'
        folder.mkdir()
        link = directory / 'link.json'
        link.symlink_to(good)
        large = directory / 'large.json'
        large.write_bytes(b' ' * (1024 * 1024 + 1))
        outside = self.root / 'outside.json'
        outside.write_text('{}')
        cases = {'fifo': (fifo, digest, 'bounded regular file'), 'directory': (folder, digest, None),
                 'symlink': (link, digest, None),
                 'oversized': (large, hashlib.sha256(large.read_bytes()).hexdigest(), 'bounded regular file'),
                 'replaced': (good, hashlib.sha256(b'{"changed": true}').hexdigest(), 'digest changed'),
                 'outside task': (outside, digest, 'inside this task directory'),
                 'relative': (Path('selection.json'), digest, 'inside this task directory')}
        for name, (path, value, message) in cases.items():
            with self.subTest(case=name):
                if message:
                    with self.assertRaisesRegex(ValueError, message):
                        register(path, value)
                else:
                    with self.assertRaises((ValueError, OSError)):
                        register(path, value)
        with self.assertRaisesRegex(ValueError, 'exact SHA-256'):
            register(good, 'not-a-digest')
        self.assertNotIn('quota_selection', tasks.read_task(self.root, task['id']))

    def registered_exhausted_codex(self):
        """The Q36 path: real tasks.py quota with a fixed-transport fake returning the saved camelCase shape."""
        task = tasks.run(self.args(), self.root)['task']
        repo = self.root / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        task.update(cwd=str(repo), source_cwd=str(repo), workspace_mode='repository_read')
        tasks.save_task(self.root, task)
        home = self.root / 'home'
        prepared = home / '.agents' / 'codex-homes' / 'dev'
        prepared.mkdir(parents=True)
        executable = self.root / 'fake-codex-binary'
        executable.write_bytes(b'synthetic executable fixture')
        executable.chmod(0o700)
        exe_stat = quota.executable_stat(executable)
        plan = {'harness': 'codex', 'route': 'herdr1', 'cwd': str(repo), 'profile': 'dev',
                'model': 'gpt-6.1-sol', 'effort': 'high', 'codex_home': str(prepared),
                'env_set': {'CODEX_HOME': str(prepared)}, 'native_executable': str(executable),
                'native_executable_stat': exe_stat}
        path = self.root / task['id'] / 'plan.json'
        path.write_text(json.dumps(plan))
        raw = json.dumps({'id': 2, 'result': {'accountId': 'synthetic-account', 'ordinaryUsageAllowed': False,
            'rateLimits': {'limitId': 'codex', 'spendControlReached': False,
                           'primary': {'usedPercent': 100, 'resetsAt': 4102444800}, 'secondary': None}}}).encode()
        def fake_rpc(directory, codex_home, actual_exe, actual_stat, *, deadline):
            return {'status': 'received', 'reason': 'registered_transport_required',
                    'process_proof': {'pid': 1, 'start_identity': 'fixture', 'executable_stat': actual_stat}}, raw
        argv = ['quota', task['id'], '--owner', 'controller', '--plan', str(path),
                '--plan-sha256', hashlib.sha256(path.read_bytes()).hexdigest()]
        with patch.dict(os.environ, {'COS_STATE_DIR': str(self.root)}), patch.object(tasks.Path, 'home', return_value=home), \
             patch.object(tasks.quota, 'codex_status_rpc', side_effect=fake_rpc), \
             patch.object(tasks.placement, 'verify_quota_plan', return_value=True, create=True), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tasks.main(argv), 0)
        current = tasks.read_task(self.root, task['id'])
        self.codex_plan_path = path
        return current, current['quota_rpc_history'][0], prepared, executable

    def agy_alternative_fixture(self):
        """An auto-v1 task, a synthetic native agy executable and saved catalogs inside the task."""
        task = tasks.run(self.args(), self.root)['task']
        directory = self.root / task['id']
        executable = self.root / 'fake-agy-binary'
        executable.write_bytes(b'synthetic agy fixture')
        executable.chmod(0o700)
        catalogs = {'hydrogen': ['gemini-4-hydrogen-low', 'gemini-4-hydrogen-medium', 'gemini-4-hydrogen-high'],
                    'both': ['gemini-4-hydrogen-high', 'gemini-4-neon-high', 'gemini-4-neon-xhigh'],
                    'neither': ['gemini-4-hydrogen-medium']}
        for name, models in catalogs.items():
            write_agy_catalog(directory / ('catalog-' + name + '.json'), executable, models)
        return task, directory, executable

    def agy_plan_file(self, task, executable, model, catalog):
        """A native-default agy plan as worker-profile prepare writes it, frozen to `catalog`."""
        effort = quota.agy.VARIANTS[model]
        plan = {'harness': 'agy', 'route': 'herdr1', 'cwd': task['cwd'], 'profile': 'dev', 'model': model,
                'effort': effort, 'reason': 'fixture', 'task_id': task['id'],
                'owner_epoch': tasks.placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
                'profile_isolated': False, 'launch_ready': False, 'native_route_supported': True, 'profile_file': None,
                'instruction_bytes': None, 'instruction_sha256': None,
                'argv': ['agy', '--model', model, '--effort', effort],
                'env_set': {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}, 'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL'],
                'catalog_path': str(catalog), 'catalog_sha256': hashlib.sha256(catalog.read_bytes()).hexdigest(),
                'native_executable': str(executable), 'native_executable_stat': quota.agy.executable_stat(executable)}
        path = self.root / task['id'] / ('plan-' + model + '-' + catalog.stem + '.json')
        path.write_text(json.dumps(plan))
        return path

    def agy_selection_document(self, task, plan, work_type='Documents, PRDs', stage=None):
        return {'schema': 'quota-selection-request-v1', 'task_id': task['id'],
                'owner_epoch': tasks.placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
                'work_type': work_type, 'stage': stage,
                'review_author': 'codex' if work_type == 'Review, security' else None, 'failed_check': False,
                'long_work': False, 'base_models': None, 'profile': 'dev', 'route': 'herdr1',
                'allowed_harnesses': ['agy'], 'required_tools': [],
                'plans': {'agy': {'path': str(plan), 'sha256': hashlib.sha256(plan.read_bytes()).hexdigest()}}}

    def test_selection_accepts_catalog_alternative_and_refuses_skipping_preferred(self):
        task, directory, executable = self.agy_alternative_fixture()
        at = int(tasks.datetime.now(tasks.timezone.utc).timestamp())
        def select(model, catalog, work_type='Documents, PRDs', stage=None):
            plan = self.agy_plan_file(task, executable, model, directory / ('catalog-' + catalog + '.json')
                                      if isinstance(catalog, str) else catalog)
            return tasks.selection_inputs(self.root, task, self.agy_selection_document(task, plan, work_type, stage), at)
        high = [{'model': 'gemini-4-neon-high', 'effort': 'high'}, {'model': 'gemini-4-hydrogen-high', 'effort': 'high'}]
        xhigh = [{'model': 'gemini-4-neon-xhigh', 'effort': 'xhigh'}] + high
        accepted = (('Documents, PRDs', None, 'gemini-4-hydrogen-high', 'hydrogen', 1, high),
                    ('Documents, PRDs', None, 'gemini-4-neon-high', 'both', 0, high),
                    ('Review, security', None, 'gemini-4-hydrogen-high', 'hydrogen', 1, high),
                    ('Research, many sources', 'synthesis', 'gemini-4-hydrogen-high', 'hydrogen', 1, high),
                    ('Implementation, exacting', None, 'gemini-4-hydrogen-high', 'hydrogen', 2, xhigh),
                    ('Implementation, ambiguous, multi-file or migration', 'plan', 'gemini-4-neon-xhigh', 'both', 0, xhigh))
        for work, stage, model, catalog, index, alternatives in accepted:
            with self.subTest(accepted=work, model=model, catalog=catalog):
                try:
                    selected = select(model, catalog, work, stage)
                except ValueError as error:
                    self.fail('the first alternative its catalog lists was refused: ' + str(error))
                cell = selected['context']['row']['cells']['agy']
                self.assertEqual((cell['model'], cell['effort'], cell.get('alternative_index')),
                                 (model, quota.agy.VARIANTS[model], index))
                self.assertEqual(cell.get('alternatives'), alternatives)
                self.assertEqual(selected['decision']['outcome']['selected'], 'agy')
                self.assertEqual(selected['decision']['context_sha256'], hashlib.sha256(json.dumps(
                    selected['context'], sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest())
        refused = (
            ('skips a listed preferred model', 'gemini-4-hydrogen-high', 'both',
             r'agy plan model gemini-4-hydrogen-high/high is not the first row alternative in its saved catalog '
             r'\(expected gemini-4-neon-high/high\)'),
            ('model outside the alternatives', 'gemini-4-hydrogen-medium', 'hydrogen',
             r'gemini-4-hydrogen-medium/medium is not the first row alternative .*\(expected gemini-4-hydrogen-high/high\)'),
            ('catalog lists no alternative', 'gemini-4-hydrogen-medium', 'neither',
             r'agy catalog lists none of the row alternatives: gemini-4-neon-high/high, gemini-4-hydrogen-high/high'),
            ('model missing from its catalog', 'gemini-4-neon-high', 'hydrogen',
             'agy model or label is not in the saved native catalog'))
        for case, model, catalog, message in refused:
            with self.subTest(refused=case), self.assertRaisesRegex(ValueError, message):
                select(model, catalog)
        with self.subTest(refused='exacting skips neon-high'), self.assertRaisesRegex(
                ValueError, r'\(expected gemini-4-neon-xhigh/xhigh\)'):
            select('gemini-4-neon-high', 'both', 'Implementation, exacting')
        # The plan's catalog is confined to the task before any alternative is resolved from it.
        outside = self.root / 'outside-catalog.json'
        write_agy_catalog(outside, executable, ['gemini-4-neon-high'])
        with patch.object(tasks.agy, 'catalog_variants', side_effect=ValueError('catalog read before confinement')), \
                self.assertRaisesRegex(ValueError, 'agy catalog must be inside this task directory'):
            select('gemini-4-neon-high', outside)
        # A row without alternatives keeps the exact cell work_row returns, so its context hash is unchanged.
        try:
            single = select('gemini-4-hydrogen-high', 'hydrogen', 'Operations, infrastructure changes')
        except ValueError as error:
            self.fail('a single-model agy row was refused: ' + str(error))
        self.assertEqual(single['context']['row']['cells']['agy'],
                         {'model': 'gemini-4-hydrogen-high', 'effort': 'high', 'profile_isolated': False})

    def test_attempt_and_dispatch_bind_the_resolved_agy_alternative(self):
        """Sites 2 and 3 compare against the recomputed context, which holds the resolved alternative."""
        task, directory, executable = self.agy_alternative_fixture()
        plan = self.agy_plan_file(task, executable, 'gemini-4-hydrogen-high', directory / 'catalog-hydrogen.json')
        request = directory / 'selection.json'
        request.write_text(json.dumps(self.agy_selection_document(task, plan)))
        def reserve(model):
            return tasks.run(tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'agy',
                '--model', model, '--effort', 'high', '--profile', 'dev', '--route', 'herdr1',
                '--default-plan', str(plan), '--reason', 'fixture']), self.root)
        try:
            registered = tasks.run(tasks.parser().parse_args(['quota', task['id'], '--owner', 'controller',
                '--selection-file', str(request), '--selection-sha256',
                hashlib.sha256(request.read_bytes()).hexdigest()]), self.root)
        except ValueError as error:
            self.fail('the hydrogen alternative selection was not registered: ' + str(error))
        cell = registered['selection']['context']['row']['cells']['agy']
        self.assertEqual((cell['model'], cell.get('alternative_index')), ('gemini-4-hydrogen-high', 1))
        with self.assertRaisesRegex(ValueError, 'attempt differs from its registered quota selection'):
            reserve('gemini-4-neon-high')
        self.assertEqual(tasks.read_task(self.root, task['id'])['attempts'], [])
        try:
            reserve('gemini-4-hydrogen-high')
        except ValueError as error:
            self.fail('the resolved alternative was refused at reservation: ' + str(error))
        saved = tasks.read_task(self.root, task['id'])
        try:
            self.assertIs(tasks.placement.verify_auto_dispatch(self.root, saved, saved['attempts'][-1],
                                                               types.SimpleNamespace()), True)
        except ValueError as error:
            self.fail('the reserved alternative failed dispatch verification: ' + str(error))
        forged = json.loads(json.dumps(saved))
        forged['attempts'][-1]['model'] = 'gemini-4-neon-high'
        with self.assertRaisesRegex(ValueError, 'reserved worker differs from registered selection'):
            tasks.placement.verify_auto_dispatch(self.root, forged, forged['attempts'][-1], types.SimpleNamespace())

    def test_preferred_exhausted_selects_available_alternate_without_owner(self):
        task, receipt, prepared, executable = self.registered_exhausted_codex()
        directory = self.root / task['id']
        claude_plan = directory / 'claude-plan.json'
        claude_plan.write_text(json.dumps({'harness': 'claude', 'model': 'sonnet', 'effort': 'medium',
                                           'profile': 'dev', 'route': 'herdr1'}))
        document = {'schema': 'quota-selection-request-v1', 'task_id': task['id'],
            'owner_epoch': tasks.placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
            'work_type': 'Implementation, well specified', 'stage': None, 'review_author': None,
            'failed_check': False, 'long_work': False, 'base_models': None, 'profile': 'dev', 'route': 'herdr1',
            'allowed_harnesses': ['codex', 'claude'], 'required_tools': [],
            'plans': {name: {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
                      for name, path in (('codex', self.codex_plan_path), ('claude', claude_plan))}}
        at = int(tasks.datetime.now(tasks.timezone.utc).timestamp())
        with patch.object(tasks.placement, 'verify_quota_plan', return_value=True, create=True), \
             patch.object(tasks.placement, 'verify_claude_plan', return_value=True, create=True), \
             patch.object(tasks.shutil, 'which', return_value=str(executable)), \
             patch.object(tasks.quota, 'codex_status_rpc', side_effect=AssertionError('selection must not probe')):
            try:
                selected = tasks.selection_inputs(self.root, task, document, at)
            except ValueError as error:
                self.fail('registered Codex exhaustion did not select the alternate: ' + str(error))
        outcome = selected['decision']['outcome']
        self.assertEqual((outcome['status'], outcome['selected'], outcome['launch_basis'], outcome['skipped']),
                         ('selected', 'claude', 'preferred_unknown', ['codex']))
        self.assertEqual(selected['signals']['codex']['status'], 'exhausted')
        self.assertEqual(selected['signals']['claude']['status'], 'unknown')
        self.assertNotIn('needs_owner', json.dumps(selected['decision']))
        self.assertFalse(list(directory.glob('quota-question-*.json')))
        self.q01_document = document

    def test_unknown_round_probes_each_harness_scope_once(self):
        self.test_preferred_exhausted_selects_available_alternate_without_owner()
        task = tasks.read_task(self.root, tasks.ledger_tasks(self.root)[0]['id'])
        executable = self.root / 'fake-codex-binary'
        at = int(tasks.datetime.now(tasks.timezone.utc).timestamp())
        # Only the registered receipt for this exact plan scope counts; another scope is never reused.
        foreign = dict(task['quota_rpc_history'][0], plan_sha256='f' * 64)
        task['quota_rpc_history'] = [foreign]
        calls = []
        with patch.object(tasks.placement, 'verify_quota_plan', return_value=True, create=True), \
             patch.object(tasks.placement, 'verify_claude_plan', return_value=True, create=True), \
             patch.object(tasks.shutil, 'which', return_value=str(executable)), \
             patch.object(tasks.quota, 'codex_status_rpc', side_effect=lambda *a, **k: calls.append(a)):
            selected = tasks.selection_inputs(self.root, task, self.q01_document, at)
        self.assertEqual(calls, [], 'a selection round never probes a model or reads quota again')
        outcome = selected['decision']['outcome']
        self.assertEqual((outcome['selected'], outcome['launch_basis'], outcome['skipped']), ('codex', 'preferred_unknown', []))
        self.assertEqual(selected['signals']['codex']['reason'], 'no_verified_native_quota')

    def test_unknown_reset_codex_clears_only_by_a_later_registered_positive_rpc(self):
        """Y5 quota_reset_wait: a bound read-only inspection, never readiness, a stale or a foreign receipt."""
        task, first, prepared, executable = self.registered_exhausted_codex()
        home = self.root / 'home'
        plan = json.loads(self.codex_plan_path.read_text())
        def register(used):
            raw = json.dumps({'id': 2, 'result': {'accountId': 'synthetic-account', 'ordinaryUsageAllowed': used < 100,
                'rateLimits': {'limitId': 'codex', 'spendControlReached': False,
                               'primary': {'usedPercent': used, 'resetsAt': 4102444800}, 'secondary': None}}}).encode()
            def fake_rpc(directory, codex_home, actual_exe, actual_stat, *, deadline):
                return {'status': 'received', 'reason': 'registered_transport_required',
                        'process_proof': {'pid': 1, 'start_identity': 'fixture', 'executable_stat': actual_stat}}, raw
            argv = ['quota', task['id'], '--owner', 'controller', '--plan', str(self.codex_plan_path),
                    '--plan-sha256', hashlib.sha256(self.codex_plan_path.read_bytes()).hexdigest()]
            with patch.dict(os.environ, {'COS_STATE_DIR': str(self.root)}), patch.object(tasks.Path, 'home', return_value=home), \
                 patch.object(tasks.quota, 'codex_status_rpc', side_effect=fake_rpc), \
                 patch.object(tasks.placement, 'verify_quota_plan', return_value=True, create=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tasks.main(argv), 0)
            return tasks.read_task(self.root, task['id'])['quota_rpc_history'][-1]
        early = register(10)
        current = tasks.read_task(self.root, task['id'])
        current.update(state='needs-user', attempts=[{'number': 1, 'kind': 'codex', 'nonce': 'a' * 16, 'route': 'herdr1',
                                                      'plan': str(self.codex_plan_path), 'launch_plan': plan}])
        tasks.save_task(self.root, current)
        episode = {'state': 'quota_reset_wait', 'task': task['id'], 'harness': 'codex', 'attempt': 1, 'reset': None,
                   'generation': 1, 'owner_epoch': tasks.placement.owner_epoch(current),
                   'lineage_digest': tasks.lineage_snapshot(self.root, current)['digest'],
                   'exclusions_digest': quota.exclusion_digest([]), 'hold_generation': None,
                   'observed_at': early['observed_at']}
        current['quota_episode'] = episode
        tasks.save_task(self.root, current)
        def clear(receipt, path=None, **changes):
            saved = tasks.read_task(self.root, task['id'])
            saved['quota_episode'] = dict(episode, **changes)
            tasks.save_task(self.root, saved)
            target = path or Path(receipt['path'])
            argv = ['quota-clear', task['id'], '--owner', 'controller', '--inspection-file', str(target),
                    '--inspection-sha256', hashlib.sha256(target.read_bytes()).hexdigest()]
            with patch.object(tasks.Path, 'home', return_value=home):
                return tasks.run(tasks.parser().parse_args(argv), self.root)
        refused = 'quota clearance requires a bound native inspection'
        with self.subTest(case='positive observed before the interruption'), self.assertRaisesRegex(ValueError, refused):
            clear(early)
        exhausted = register(100)
        with self.subTest(case='later receipt still exhausted'), self.assertRaisesRegex(ValueError, refused):
            clear(exhausted)
        positive = register(10)
        copy = self.root / task['id'] / 'unregistered-copy.json'
        copy.write_bytes(Path(positive['path']).read_bytes())
        copy.chmod(0o600)
        with self.subTest(case='same bytes, unregistered path'), self.assertRaisesRegex(ValueError, refused):
            clear(positive, path=copy)
        with self.subTest(case='agy has no read-only status source'), self.assertRaisesRegex(ValueError, refused):
            clear(positive, harness='agy')
        with self.subTest(case='known reset waits for its time'), self.assertRaisesRegex(ValueError, refused):
            clear(positive, reset=4102444800)
        foreign = self.root / task['id'] / 'other-plan.json'
        foreign.write_text(json.dumps(dict(plan, model='gpt-6-luna')))
        saved = tasks.read_task(self.root, task['id'])
        saved['attempts'][0]['plan'] = str(foreign)
        saved['attempts'][0]['launch_plan'] = json.loads(foreign.read_text())
        tasks.save_task(self.root, saved)
        with self.subTest(case='receipt for another prepared plan'), self.assertRaisesRegex(ValueError, refused):
            clear(positive)
        saved['attempts'][0]['plan'] = str(self.codex_plan_path)
        saved['attempts'][0]['launch_plan'] = plan
        tasks.save_task(self.root, saved)
        try:
            cleared = clear(positive)['task']['quota_episode']
        except ValueError as error:
            self.fail('a later registered positive RPC for the same prepared home must clear: ' + str(error))
        self.assertTrue(cleared['inspection_cleared'])
        self.assertEqual(cleared['clearance_receipts'][-1]['path'], positive['path'])
        self.assertEqual(cleared['harness'], 'codex')

    def test_required_tools_need_declared_mcp_server_in_each_candidate_config(self):
        """Q11 + controller amendment Z1: a declaration in the candidate's own config, never a CLI or a name."""
        task, receipt, prepared, executable = self.registered_exhausted_codex()
        home = self.root / 'home'
        directory = self.root / task['id']
        claude_plan = directory / 'claude-plan.json'
        claude_plan.write_text(json.dumps({'harness': 'claude', 'model': 'sonnet', 'effort': 'medium',
                                           'profile': 'dev', 'route': 'herdr1'}))
        agy_stat = tasks.agy.executable_stat(executable)
        agy_catalog = directory / 'agy-catalog.json'
        agy_catalog.write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
            'executable_stat': agy_stat,
            'models': [{'id': 'gemini-4-hydrogen-medium', 'label': 'Gemini 4 Hydrogen (Medium)'}]}))
        agy_plan = directory / 'agy-plan.json'
        agy_plan.write_text(json.dumps({'harness': 'agy', 'route': 'herdr1', 'cwd': task['cwd'], 'profile': 'dev',
            'model': 'gemini-4-hydrogen-medium', 'effort': 'medium', 'reason': 'fixture', 'task_id': task['id'],
            'owner_epoch': tasks.placement.owner_epoch(task),
            'origin_receipt_sha256': task['origin']['receipt_sha256'], 'profile_isolated': False,
            'launch_ready': False, 'native_route_supported': True, 'profile_file': None,
            'instruction_bytes': None, 'instruction_sha256': None,
            'argv': ['agy', '--model', 'gemini-4-hydrogen-medium', '--effort', 'medium'],
            'env_set': {'AGY_CLI_DISABLE_AUTO_UPDATE': 'true'}, 'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL'],
            'catalog_path': str(agy_catalog),
            'catalog_sha256': hashlib.sha256(agy_catalog.read_bytes()).hexdigest(),
            'native_executable': str(executable), 'native_executable_stat': agy_stat}))
        codex_config = prepared / 'config.toml'
        claude_config = home / '.claude.json'
        agy_config = home / '.gemini' / 'config' / 'mcp_config.json'
        agy_config.parent.mkdir(parents=True, exist_ok=True)
        def declare(codex_servers, claude_servers, agy_servers=('aws-knowledge',), mode=0o600):
            codex_config.write_text(''.join('[mcp_servers.%s]\ncommand = "fixture"\n' % name for name in codex_servers))
            claude_config.write_text(json.dumps({'mcpServers': {name: {'type': 'http', 'url': 'https://fixture.sample.example'}
                                                                for name in claude_servers}}))
            agy_config.write_text(json.dumps({'mcpServers': {name: {'serverUrl': 'https://fixture.sample.example'}
                                                             for name in agy_servers}}))
            codex_config.chmod(0o600)
            claude_config.chmod(mode)
            agy_config.chmod(mode)
        def document(tools, allowed=('codex', 'claude'), codex_plan=None):
            plans = {'codex': codex_plan or self.codex_plan_path, 'claude': claude_plan, 'agy': agy_plan}
            return {'schema': 'quota-selection-request-v1', 'task_id': task['id'],
                'owner_epoch': tasks.placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
                'work_type': 'Implementation, well specified', 'stage': None, 'review_author': None,
                'failed_check': False, 'long_work': False, 'base_models': None, 'profile': 'dev', 'route': 'herdr1',
                'allowed_harnesses': list(allowed), 'required_tools': list(tools),
                'plans': {name: {'path': str(plans[name]), 'sha256': hashlib.sha256(plans[name].read_bytes()).hexdigest()}
                          for name in allowed}}
        at = int(tasks.datetime.now(tasks.timezone.utc).timestamp())
        def select(doc):
            with patch.object(tasks.Path, 'home', return_value=home), \
                 patch.object(tasks.placement, 'verify_quota_plan', return_value=True, create=True), \
                 patch.object(tasks.placement, 'verify_claude_plan', return_value=True, create=True), \
                 patch.object(tasks.shutil, 'which', return_value=str(executable)):
                return tasks.selection_inputs(self.root, task, doc, at)
        declare(['aws-knowledge'], ['aws-knowledge', 'gmail'], ['aws-knowledge'])
        try:
            selected = select(document(['mcp:aws-knowledge']))
            selected_agy = select(document(['mcp:aws-knowledge'], allowed=('agy', 'codex', 'claude')))
        except ValueError as error:
            self.fail('declared MCP servers on candidates were refused: ' + str(error))
        recorded = selected['context']['required_tools']
        self.assertEqual(recorded['evidence_class'], 'declared in deployed config; connection and auth not verified')
        self.assertEqual({(item['harness'], item['path']) for item in recorded['declarations']},
                         {('codex', str(codex_config)), ('claude', str(claude_config))})
        self.assertEqual({(item['harness'], item['path']) for item in selected_agy['context']['required_tools']['declarations']},
                         {('agy', str(agy_config)), ('codex', str(codex_config)), ('claude', str(claude_config))})
        files = {item['harness']: item['file_sha256'] for item in selected['tool_evidence']['declarations']}
        self.assertEqual(files['claude'], hashlib.sha256(claude_config.read_bytes()).hexdigest())
        self.assertNotRegex(json.dumps(selected['tool_evidence']).lower(), 'available|connected')
        self.assertEqual(selected['decision']['outcome']['selected'], 'claude')
        self.assertEqual(selected_agy['decision']['outcome']['selected'], 'agy')
        # Negatives: an undeclared server (even with a same-named CLI on PATH), a bare name, agy missing server.
        foreign = directory / 'codex-foreign-home.json'
        foreign.write_text(json.dumps(dict(json.loads(self.codex_plan_path.read_text()), codex_home='/foreign/codex-home')))
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'roon').write_text('#!/bin/sh\n')
        (bin_dir / 'roon').chmod(0o700)
        with patch.dict(os.environ, {'PATH': str(bin_dir) + os.pathsep + os.environ.get('PATH', '')}):
            for name, doc in (('undeclared server', document(['mcp:roon'])),
                              ('declared name without the mcp grammar', document(['gmail'], allowed=('claude',))),
                              ('one candidate lacks it', document(['mcp:gmail'])),
                              ('agy lacks it', document(['mcp:gmail'], allowed=('claude', 'agy'))),
                              ('plan names another Codex home', document(['mcp:aws-knowledge'], codex_plan=foreign))):
                with self.subTest(case=name), self.assertRaisesRegex(ValueError, 'required tool availability is unverified'):
                    select(doc)
        # Tightening 1: a shared-writable or symlinked declaration file is not evidence.
        declare(['aws-knowledge'], ['aws-knowledge'], ['aws-knowledge'], mode=0o664)
        with self.assertRaisesRegex(ValueError, 'private regular file'):
            select(document(['mcp:aws-knowledge']))
        with self.assertRaisesRegex(ValueError, 'private regular file'):
            select(document(['mcp:aws-knowledge'], allowed=('agy',)))
        declare(['aws-knowledge'], ['aws-knowledge'], ['aws-knowledge'])
        real = home / 'claude-real.json'
        claude_config.rename(real)
        claude_config.symlink_to(real)
        with self.assertRaisesRegex(ValueError, 'private regular file'):
            select(document(['mcp:aws-knowledge']))
        claude_config.unlink()
        real.rename(claude_config)
        agy_real = home / 'agy-real.json'
        agy_config.rename(agy_real)
        agy_config.symlink_to(agy_real)
        with self.assertRaisesRegex(ValueError, 'private regular file'):
            select(document(['mcp:aws-knowledge'], allowed=('agy',)))
        agy_config.unlink()
        agy_real.rename(agy_config)
        # The call site refuses a missing verifier and a record that claims more than a declaration.
        with patch.object(tasks.placement, 'verify_required_tools', None), \
             self.assertRaisesRegex(ValueError, 'required tool availability is unverified'):
            select(document(['mcp:aws-knowledge']))
        forged = {'schema': 'required-tools-declaration-v1', 'evidence_class': 'available',
                  'declarations': [{'harness': name, 'tool': 'mcp:aws-knowledge', 'path': '/x', 'file_sha256': '0' * 64,
                                    'declaration_sha256': '0' * 64} for name in ('codex', 'claude')]}
        with patch.object(tasks.placement, 'verify_required_tools', return_value=forged), \
             self.assertRaisesRegex(ValueError, 'required tool availability is unverified'):
            select(document(['mcp:aws-knowledge']))

    def test_codex_prestart_native_exhaustion_falls_back_without_prior_execution(self):
        task, receipt, prepared, executable = self.registered_exhausted_codex()
        at = int(tasks.datetime.now(tasks.timezone.utc).timestamp())
        def propose(current=None, **overrides):
            return tasks.prestart_codex_skip_proposal(self.root, current or task, receipt,
                codex_home=overrides.get('codex_home', prepared), executable=executable, at=overrides.get('at', at))
        try:
            proposal = propose()
        except ValueError as error:
            self.fail('registered exhaustion with an empty lineage was refused: ' + str(error))
        self.assertEqual((proposal['authority'], proposal['harness'], proposal['signal']['status']),
                         ('proposal_only', 'codex', 'exhausted'))
        self.assertEqual(proposal['members'], [task['id']])
        # The skip only moves Codex aside; Claude then starts as preferred_unknown, not as proven available.
        outcome = quota.select(['codex', 'claude'], {'codex': proposal['signal']}, at)
        self.assertEqual((outcome['selected'], outcome['launch_basis'], outcome['skipped']),
                         ('claude', 'preferred_unknown', ['codex']))
        with self.assertRaisesRegex(ValueError, 'fresh registered status'):
            propose(at=at + 61)
        with self.assertRaisesRegex(ValueError, 'scope changed'):
            propose(codex_home=self.root)
        for signal in (quota.unknown('fixture'), {'status': 'available', 'reason': 'ordinary_usage_allowed', 'reset': None}):
            with self.subTest(signal=signal['status']), patch.object(tasks, 'registered_codex_signal', return_value=signal):
                try:
                    propose()
                except ValueError as error:
                    self.assertIn('registered native exhaustion', str(error))
                    continue
                except TypeError as error:
                    self.fail('a non-exhausted signal reached the skip proposal: ' + str(error))
                self.fail('a non-exhausted signal produced a skip proposal')
        unknown = dict(receipt, sha256='0' * 64)
        with self.assertRaisesRegex(ValueError, 'not registered'):
            tasks.prestart_codex_skip_proposal(self.root, task, unknown, codex_home=prepared,
                                               executable=executable, at=at)
        # Any execution anywhere in the request/action lineage removes the exception.
        index = tasks.lineage_index_path(self.root, task['origin'])
        before = index.read_bytes()
        for kind in ('start', 'helper_start', 'ambiguous_start'):
            try:
                tasks.append_lineage_index(self.root, task['origin'], {'kind': kind, 'task_id': task['id'], 'attempt': 1})
                with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'zero-execution lineage'):
                    propose()
            finally:
                index.write_bytes(before)
        predecessor = dict(task, id='ffffffffffffffff', attempts=[{'number': 1, 'kind': 'codex', 'native_started': True}])
        tasks.save_task(self.root, predecessor)
        with self.assertRaises(ValueError):
            propose()

    def test_all_harness_suffixes_refuse_policy_overrides_on_reuse_and_helpers(self):
        task = tasks.run(self.args(), self.root)['task']
        home = self.root / 'floor-home'
        floor = home / '.claude/worker-floor'
        source = home / 'Projects/setup/cookbooks/claude-code/files/worker-floor'
        floor.mkdir(parents=True)
        source.mkdir(parents=True)
        for name in ('docs.json', 'impl.json'):
            for directory in (floor, source):
                (directory / name).write_text('{"permissions": {"deny": ["Bash(rm -rf *)"]}}\n')
                (directory / name).chmod(0o600)
        tools = 'Bash,Read,Edit,Write,Skill,ToolSearch,Agent,AskUserQuestion'
        with patch.object(tasks.Path, 'home', return_value=home):
            known = [['--settings', str(floor / 'docs.json')], ['--settings', str(floor / 'impl.json'), '--tools', tools]]
            for options in known:
                try:
                    tasks.validate_launch_options(self.root, task, 'claude', options)
                except ValueError as error:
                    self.fail('a row-specific Claude worker floor was refused: ' + str(error))
            smuggled = [['--settings', str(self.root / 'arbitrary.json')], ['--settings=' + str(floor / 'docs.json')],
                        ['--dangerously-skip-permissions'], ['--permission-mode', 'bypassPermissions'],
                        ['--settings', str(floor / 'docs.json'), '--settings', str(floor / 'impl.json')],
                        ['--settings', str(floor / 'impl.json'), '--tools', tools + ',WebFetch'],
                        ['--disallowedTools', 'Bash'], ['-c', 'approval_policy="never"']]
            for options in smuggled:
                with self.subTest(claude=options), self.assertRaises(ValueError):
                    tasks.validate_launch_options(self.root, task, 'claude', options)
            for harness in ('codex', 'agy'):
                for options in (['-c', 'model=x'], ['--config', 'a=b'], ['--dangerously-bypass-approvals-and-sandbox'],
                                ['--mode', 'auto'], ['resume', 'last']):
                    with self.subTest(harness=harness, options=options), self.assertRaisesRegex(ValueError, 'must be empty'):
                        tasks.validate_launch_options(self.root, task, harness, options)
            # A tampered deployed floor no longer matches its setup source.
            (floor / 'docs.json').write_text('{"permissions": {"allow": ["Bash(*)"]}}\n')
            with self.assertRaisesRegex(ValueError, 'differs from its setup source'):
                tasks.validate_launch_options(self.root, task, 'claude', known[0])
            (floor / 'docs.json').write_text('{"permissions": {"deny": ["Bash(rm -rf *)"]}}\n')
            (floor / 'docs.json').chmod(0o666)
            with self.assertRaisesRegex(ValueError, 'private regular file'):
                tasks.validate_launch_options(self.root, task, 'claude', known[0])

    def trusted_codex_repository(self):
        home = self.root / 'trusted-home'
        repo = home / 'Projects' / 'repo'
        repo.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        main = home / '.codex/config.toml'
        profile = home / '.agents/codex-homes/dev/config.toml'
        main.parent.mkdir(parents=True)
        profile.parent.mkdir(parents=True)
        trust = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(repo))
        main.write_text(trust)
        profile.write_text(trust)
        return home, repo

    def test_new_freezes_real_receipt_and_enforces_three_attempt_budget(self):
        task = tasks.run(self.args(), self.root)['task']
        frozen = self.root / task['id'] / 'owner-request.json'
        self.assertEqual(frozen.read_bytes(), self.receipt.read_bytes())
        self.assertEqual(task['origin']['request_key'], 'request-1')
        self.assertEqual(task['workspace_mode'], 'no_repository')
        with self.assertRaisesRegex(ValueError, 'owner decision'):
            tasks.run(self.args('--max-attempts', '4'), self.root)

    def test_rerun_inherits_completed_and_active_quota_episode_history(self):
        task = tasks.run(self.args(), self.root)['task']
        done = {'generation': 1, 'state': 'completed', 'question': 'first', 'decisions': [{'choice': 'wait_same'}]}
        active = {'generation': 2, 'state': 'post_start_owner_pending', 'harness': 'codex', 'reset': 4102444800,
                  'question': 'second', 'decisions': []}
        task['quota_episode_history'] = [done]
        task['quota_episode'] = active
        tasks.save_task(self.root, task)
        successor = tasks.run(self.args(), self.root)['task']
        self.assertEqual(successor['quota_episode_history'], [done])
        self.assertEqual(successor['quota_episode'], active)
        self.assertEqual(quota.dispatch_gate(successor, 'claude', 100), 'quota_episode_pending')
        third = tasks.run(self.args(), self.root)['task']
        self.assertEqual(third['quota_episode_history'], [done])
        self.assertEqual(third['quota_episode'], active)

    def test_task_worktree_owner_receipt_precedes_codex_reserve(self):
        home = self.root / 'home'
        repo = home / 'Projects' / 'repo'
        repo.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c',
                        'user.email=fixture@sample.example', '-c', 'commit.gpgsign=false',
                        'commit', '--allow-empty', '-qm', 'fixture'], check=True)
        base = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
        worktree = self.root / 'wt'
        subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-q', '-b', 'fixture-task', str(worktree)], check=True)
        args = self.args()
        args.cwd = str(repo)
        args.workspace_mode = 'repository_write'
        task = tasks.run(args, self.root)['task']
        task['quota_selection'] = {'fixture': True}
        tasks.save_task(self.root, task)
        self.caller('hc')
        dispatch = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'claude',
                     '--model', 'sonnet', '--effort', 'medium', '--reason', 'fixture', '--profile', 'dev', '--route', 'hc'])
        with patch.object(tasks.Path, 'home', return_value=home):
            with self.assertRaisesRegex(ValueError, 'workspace ownership is missing'):
                tasks.run(dispatch, self.root)
        receipt_path = self.root / task['id'] / 'workspace.json'
        receipt = {'schema': 'workspace-ownership-v1', 'task': task['id'], 'owner': task['owner'],
                   'owner_epoch': tasks.placement.owner_epoch(task), 'action_id': task['origin']['action_id'],
                   'source_receipt_sha256': task['origin']['receipt_sha256'], 'worktree_path': str(worktree),
                   'branch': 'fixture-task', 'base_commit': base, 'authorization': 'task_created'}
        def write(): receipt_path.write_text(json.dumps(receipt))
        write()
        cmd = tasks.parser().parse_args(['workspace', task['id'], '--owner', 'controller', '--receipt', str(receipt_path)])
        task['state'] = 'running'
        tasks.save_task(self.root, task)
        with patch.object(tasks.Path, 'home', return_value=home):
            with self.assertRaisesRegex(ValueError, 'idle task state'):
                tasks.run(cmd, self.root)
        task['state'] = 'queued'
        tasks.save_task(self.root, task)
        with patch.object(tasks.Path, 'home', return_value=home):
            for field, value in [('task', 'foreign'), ('action_id', 'foreign'), ('owner_epoch', 'foreign'),
                                 ('branch', 'foreign'), ('source_receipt_sha256', '0' * 64)]:
                original = receipt[field]
                receipt[field] = value
                write()
                with self.subTest(field=field), self.assertRaises(ValueError):
                    tasks.run(cmd, self.root)
                self.assertEqual(tasks.read_task(self.root, task['id'])['cwd'], str(repo))
                receipt[field] = original
            write()
            (worktree / 'dirty').write_text('fixture')
            with self.assertRaisesRegex(ValueError, 'clean worktree'):
                tasks.run(cmd, self.root)
            (worktree / 'dirty').unlink()
            other = home / 'Projects' / 'other'
            subprocess.run(['git', 'clone', '-q', '--local', str(repo), str(other)], check=True)
            foreign_worktree = self.root / 'foreign-wt'
            subprocess.run(['git', '-C', str(other), 'worktree', 'add', '-q', '-b',
                            'foreign-task', str(foreign_worktree)], check=True)
            receipt.update(worktree_path=str(foreign_worktree), branch='foreign-task')
            write()
            with self.assertRaisesRegex(ValueError, 'source repository differs'):
                tasks.run(cmd, self.root)
            receipt.update(worktree_path=str(worktree), branch='fixture-task')
            write()
            attached = tasks.run(cmd, self.root)['task']
        self.assertEqual(attached['source_cwd'], str(repo))
        self.assertEqual(attached['cwd'], str(worktree))
        self.assertEqual(attached['workspace_receipt']['facts']['branch'], 'fixture-task')
        self.assertEqual(attached['workspace_receipt']['facts']['base_commit'], base)
        self.assertEqual(attached['workspace_receipt']['sha256'], hashlib.sha256(receipt_path.read_bytes()).hexdigest())
        self.assertNotIn('quota_selection', attached)
        with patch.object(tasks.Path, 'home', return_value=home):
            self.assertEqual(tasks.placement.verify_workspace_binding(self.root, attached, home)['root'], str(worktree))
            with self.assertRaisesRegex(ValueError, 'registered quota selection'):
                tasks.run(dispatch, self.root)
            before = receipt_path.read_bytes()
            receipt_path.write_bytes(before + b' ')
            with self.assertRaisesRegex(ValueError, 'receipt changed'):
                tasks.run(dispatch, self.root)
            receipt_path.write_bytes(before)
            real_stat = os.stat
            def replaced(path, *args, **kwargs):
                info = real_stat(path, *args, **kwargs)
                if Path(path) == receipt_path and kwargs.get('follow_symlinks') is False:
                    return types.SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1,
                                                 st_size=info.st_size, st_mtime_ns=info.st_mtime_ns)
                return info
            with patch.object(tasks.placement.os, 'stat', side_effect=replaced):
                with self.assertRaisesRegex(ValueError, 'record changed during read'):
                    tasks.run(dispatch, self.root)
            subprocess.run(['git', '-C', str(worktree), 'checkout', '-q', '-b', 'different-task'], check=True)
            with self.assertRaisesRegex(ValueError, 'Git metadata changed'):
                tasks.run(dispatch, self.root)
            changed = tasks.read_task(self.root, task['id'])
            changed['workspace_receipt']['facts']['branch'] = 'different-task'
            tasks.save_task(self.root, changed)
            with self.assertRaisesRegex(ValueError, 'Git metadata changed'):
                tasks.run(dispatch, self.root)
            tasks.save_task(self.root, attached)
            subprocess.run(['git', '-C', str(worktree), 'checkout', '-q', 'fixture-task'], check=True)
        second_origin = dict(self.origin, action_id='action-2')
        second_receipt = self.root / 'request-2.json'
        second_receipt.write_text(json.dumps(second_origin))
        second_args = self.args()
        second_args.cwd = str(repo)
        second_args.workspace_mode = 'repository_write'
        second_args.action_id = 'action-2'
        second_args.owner_request_ref = second_receipt
        second = tasks.run(second_args, self.root)['task']
        foreign_path = self.root / second['id'] / 'workspace.json'
        foreign = dict(receipt, task=second['id'], action_id='action-2',
                       owner_epoch=tasks.placement.owner_epoch(second),
                       source_receipt_sha256=second['origin']['receipt_sha256'])
        foreign_path.write_text(json.dumps(foreign))
        foreign_cmd = tasks.parser().parse_args(['workspace', second['id'], '--owner', 'controller',
                                               '--receipt', str(foreign_path)])
        with patch.object(tasks.Path, 'home', return_value=home):
            with self.assertRaisesRegex(ValueError, 'already owned'):
                tasks.run(foreign_cmd, self.root)
        attached['state'] = 'cancelled'
        attached['attempts'] = [{'number': 1, 'nonce': 'fixture', 'kind': 'codex', 'pane': 't1'}]
        tasks.save_task(self.root, attached)
        with patch.object(tasks.Path, 'home', return_value=home):
            with self.assertRaisesRegex(ValueError, 'already owned'):
                tasks.run(foreign_cmd, self.root)
        attached['state'] = 'queued'
        attached['attempts'] = [{'number': 1, 'nonce': 'fixture', 'kind': 'codex', 'pane': 't1'}]
        tasks.save_task(self.root, attached)
        with patch.object(tasks.Path, 'home', return_value=home):
            with self.assertRaisesRegex(ValueError, 'settled workers'):
                tasks.run(cmd, self.root)
        attached['attempts'] = []
        attached['quota_selection'] = {'fixture': 'invalidated'}
        tasks.save_task(self.root, attached)
        handoff = tasks.parser().parse_args(['handoff', task['id'], '--owner', 'controller',
                                             '--to', 'successor', '--note', 'fixture'])
        with patch.object(tasks.Path, 'home', return_value=home):
            subprocess.run(['git', '-C', str(worktree), 'checkout', '-q', '-b', 'handoff-drift'], check=True)
            transfer_files = list((self.root / task['id']).glob('workspace-transfer-*.json'))
            with self.assertRaisesRegex(ValueError, 'Git metadata changed'):
                tasks.run(handoff, self.root)
            self.assertEqual(list((self.root / task['id']).glob('workspace-transfer-*.json')), transfer_files)
            self.assertEqual(tasks.read_task(self.root, task['id'])['owner'], 'controller')
            subprocess.run(['git', '-C', str(worktree), 'checkout', '-q', 'fixture-task'], check=True)
            transferred = tasks.run(handoff, self.root)['task']
            self.assertNotIn('quota_selection', transferred)
            self.assertEqual(transferred['workspace_receipt']['sha256'], attached['workspace_receipt']['sha256'])
            self.assertEqual(tasks.placement.verify_workspace_binding(self.root, transferred, home)['root'], str(worktree))
            transfer = transferred['workspace_receipt']['transfers'][0]
            transfer_path = Path(transfer['path'])
            original_transfer = transfer_path.read_bytes()
            transfer_path.write_bytes(original_transfer + b' ')
            with self.assertRaisesRegex(ValueError, 'transfer receipt changed'):
                tasks.placement.verify_workspace_binding(self.root, transferred, home)
            transfer_path.write_bytes(original_transfer)
            handoff2 = tasks.parser().parse_args(['handoff', task['id'], '--owner', 'successor',
                                                  '--to', 'third', '--note', 'fixture'])
            twice = tasks.run(handoff2, self.root)['task']
            self.assertEqual(len(twice['workspace_receipt']['transfers']), 2)
            self.assertEqual(tasks.placement.verify_workspace_binding(self.root, twice, home)['root'], str(worktree))

    def test_codex_reserve_and_bind_recheck_trust_on_real_git_facts(self):
        home = self.root / 'home'
        repo = home / 'Projects' / 'repo'
        repo.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        main = home / '.codex/config.toml'
        profile = home / '.agents/codex-homes/dev/config.toml'
        main.parent.mkdir(parents=True)
        profile.parent.mkdir(parents=True)
        trusted = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(repo))
        main.write_text(trusted)
        profile.write_text(trusted)
        args = self.args('--quota-policy', 'legacy', '--legacy-reason', 'fixture')
        args.cwd = str(repo)
        args.workspace_mode = 'repository_read'
        task = tasks.run(args, self.root)['task']
        reserve = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'codex',
                    '--model', 'fixture', '--effort', 'high', '--reason', 'fixture', '--profile', 'dev', '--route', 'herdr1'])
        with patch.object(tasks.Path, 'home', return_value=home):
            main.write_text('')
            with self.assertRaisesRegex(ValueError, 'codex_trust_converge_required'):
                tasks.run(reserve, self.root)
            self.assertEqual(tasks.read_task(self.root, task['id'])['attempts'], [])
            main.write_text(trusted)
            reserved = tasks.run(reserve, self.root)['task']
            context = reserved['attempts'][0]['execution_context']
            self.assertEqual(context['execution_cwd'], str(repo))
            self.assertEqual(context['codex_trust']['main_root'], str(repo))
            bind = tasks.parser().parse_args(['bind', task['id'], '--owner', 'controller',
                                              '--pane', 'fixture-pane', '--terminal-id', 'fixture-terminal'])
            main.write_text(trusted + '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(home / 'Projects/other')))
            with self.assertRaisesRegex(ValueError, 'trust or repository facts changed'):
                tasks.run(bind, self.root)
            main.write_text(trusted)
            profile.write_text('')
            with self.assertRaisesRegex(ValueError, 'codex_trust_converge_required'):
                tasks.run(bind, self.root)
            self.assertIsNone(tasks.read_task(self.root, task['id'])['attempts'][0]['pane'])

    def test_attempt_execution_cwd_cannot_change_after_reservation(self):
        self.caller('hc')
        task = tasks.run(self.args('--quota-policy', 'legacy', '--legacy-reason', 'fixture'), self.root)['task']
        reserve = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'claude',
                    '--model', 'sonnet', '--effort', 'medium', '--reason', 'fixture', '--profile', 'dev', '--route', 'hc'])
        reserved = tasks.run(reserve, self.root)['task']
        self.assertEqual(reserved['attempts'][0]['execution_context']['execution_cwd'], task['cwd'])
        other = self.root / 'other'
        other.mkdir()
        reserved['cwd'] = str(other)
        tasks.save_task(self.root, reserved)
        launch = tasks.parser().parse_args(['launch-command', task['id'], '--owner', 'controller', '--prompt', 'fixture'])
        with self.assertRaisesRegex(ValueError, 'execution cwd changed'):
            tasks.run(launch, self.root)

    def test_workspace_attach_uses_attempt_frozen_cwd_and_evidence_roots(self):
        old = self.root / 'old-checkout'
        new = self.root / 'new-checkout'
        old.mkdir()
        new.mkdir()
        old_file, new_file = old / 'check.log', new / 'check.log'
        old_file.write_text('old result')
        new_file.write_text('new result')
        task = {'id': '0011223344556677', 'cwd': str(new), 'history': [], 'acceptance': ['criterion'], 'attempts': [
            {'number': 1, 'execution_context': {'execution_cwd': str(old)}}]}
        (self.root / task['id']).mkdir()
        try:
            old_result = tasks.check_file(old_file, task, self.root)[0]
        except ValueError as error:
            self.fail('the original attempt evidence was refused: ' + str(error))
        self.assertEqual(old_result, str(old_file))
        with self.assertRaisesRegex(ValueError, 'inside the task or checkout'):
            tasks.check_file(new_file, task, self.root)
        envelope = {'task_id': task['id'], 'attempt': 1, 'status': 'done', 'summary': 'fixture',
                    'artifacts': [str(old_file)], 'criteria': [
                        {'criterion': 'criterion', 'status': 'pass', 'evidence': str(old_file)}],
                    'open_questions': []}
        envelope_file = self.root / task['id'] / 'envelope.json'
        envelope_file.write_text(json.dumps(envelope))
        self.assertEqual(tasks.read_envelope(envelope_file, task, self.root)[0], envelope)
        envelope['artifacts'] = [str(new_file)]
        envelope_file.write_text(json.dumps(envelope))
        with self.assertRaisesRegex(ValueError, 'artifact must be a regular file'):
            tasks.read_envelope(envelope_file, task, self.root)
        historical = task['attempts'][0]
        historical.pop('execution_context')
        historical['placement'] = {'cwd': str(old)}
        self.assertEqual(tasks.check_file(old_file, task, self.root)[0], str(old_file))
        self.assertEqual(historical['execution_context_migration']['source'], 'placement')
        historical['placement']['other'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'migrated source changed'):
            tasks.check_file(old_file, task, self.root)
        historical.pop('placement')
        with self.assertRaisesRegex(ValueError, 'historical_context_unverified'):
            tasks.check_file(old_file, task, self.root)

    def test_spoofed_exhaustion_text_never_authorizes_fallback(self):
        task = tasks.run(self.args(), self.root)['task']
        task['state'] = 'running'
        task['attempts'] = [{'number': 1, 'nonce': 'nonce', 'kind': 'codex',
                             'native_session': 'native-fixture',
                             'execution_context': {'execution_cwd': str(self.root)}}]
        tasks.save_task(self.root, task)
        screen = self.root / task['id'] / 'screen.txt'
        screen.write_text('synthetic inspected permission screen\n')
        digest = hashlib.sha256(screen.read_bytes()).hexdigest()
        args = tasks.parser().parse_args(['policy-dialog', task['id'], '--owner', 'controller',
                                         '--screen-ref', str(screen), '--screen-sha256', digest])
        with self.assertRaisesRegex(ValueError, 'no evidenced native permission dialog shape for codex'):
            tasks.run(args, self.root)
        with patch.object(tasks.placement, 'verify_policy_screen', None), \
             self.assertRaisesRegex(ValueError, 'verification is unavailable'):
            tasks.run(args, self.root)
        proof = {'classification': 'policy_unclassified', 'attempt': 1, 'nonce': 'nonce',
                 'session': 'native-fixture', 'host': socket.gethostname(), 'receipt_sha256': digest, 'line': 1}
        for field, value in [('classification', 'technical_error'), ('nonce', 'foreign'),
                             ('session', 'foreign'), ('host', 'foreign'), ('receipt_sha256', '0' * 64), ('line', 2)]:
            with self.subTest(field=field), patch.object(tasks.placement, 'verify_policy_screen',
                                                       return_value=dict(proof, **{field: value}), create=True):
                with self.assertRaisesRegex(ValueError, 'unverified'):
                    tasks.run(args, self.root)
            self.assertNotIn('policy_hold', tasks.read_task(self.root, task['id']))
        with patch.object(tasks.placement, 'verify_policy_screen', return_value=proof, create=True):
            self.assertTrue(tasks.run(args, self.root)['recorded'])
            self.assertFalse(tasks.run(args, self.root)['recorded'])
        saved = tasks.read_task(self.root, task['id'])
        self.assertEqual(saved['policy_hold']['classification'], 'policy_unclassified')
        self.assertEqual(quota.dispatch_gate(saved, 'claude', 0), 'policy_hold')
        self.assertNotIn('quota_episode', saved)

    def test_poststart_codex_rollout_interrupt_requires_bound_native_record(self):
        task = tasks.run(self.args(), self.root)['task']
        now = datetime.now(timezone.utc).replace(microsecond=0)
        started = (now - timedelta(seconds=5)).isoformat()
        observed = (now - timedelta(seconds=2)).isoformat()
        session = '63203c83-4313-414d-a39a-981ab955448c'
        path = self.root / task['id'] / 'rollout.jsonl'
        rows = [{'type': 'session_meta', 'timestamp': started, 'payload': {'id': session, 'cwd': str(self.root)}},
                {'type': 'turn_context', 'timestamp': observed, 'payload': {'cwd': str(self.root)}},
                {'type': 'event_msg', 'timestamp': observed, 'payload': {'type': 'token_count', 'rate_limits': {
                    'limit_id': 'codex', 'primary': {'used_percent': 100,
                        'resets_at': int(now.timestamp()) + 3600}, 'secondary': None}}}]
        lines = [(json.dumps(row) + '\n').encode() for row in rows]
        path.write_bytes(b''.join(lines))
        digest = hashlib.sha256(lines[2]).hexdigest()
        attempt = {'number': 1, 'kind': 'codex', 'nonce': 'nonce', 'native_session': session,
                   'execution_context': {'execution_cwd': str(self.root)},
                   'native_binding': {'path': str(path), 'native_root': str(self.root), 'attempt': 1,
                       'nonce': 'nonce', 'host': socket.gethostname(), 'cwd': str(self.root),
                       'harness': 'codex', 'session': session, 'started_at': started}}
        task.update(state='running', attempts=[attempt])
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['quota-interrupt', task['id'], '--owner', 'controller',
                    '--rollout-sha256', digest, '--remainder', 'allowed remainder'])
        proof = {'stopped': True, 'attempt': 1, 'nonce': 'nonce', 'receipt_sha256': digest,
                 'session': session, 'host': socket.gethostname(), 'started_at': started,
                 'front_available': True, 'front_owner': 'controller'}
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=False, create=True), \
             patch.object(tasks.placement, 'verify_quota_interruption', return_value=proof, create=True):
            with self.assertRaisesRegex(ValueError, 'binding verification'):
                tasks.run(args, self.root)
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=True, create=True), \
             patch.object(tasks.placement, 'verify_quota_interruption', return_value=proof, create=True):
            args.rollout_sha256 = '0' * 64
            with self.assertRaisesRegex(ValueError, 'one bound reached'):
                tasks.run(args, self.root)
            args.rollout_sha256 = digest
            episode = tasks.run(args, self.root)['quota_episode']
        self.assertEqual(episode['state'], 'question_delivery_pending')
        self.assertEqual(episode['trigger_source'], 'native_rollout')
        self.assertEqual(episode['trigger_line'], 3)
        self.assertEqual(episode['quota_status'], 'exhausted')
        self.assertEqual(episode['coverage'], 'coverage_unverified')
        self.assertEqual(quota.dispatch_gate(tasks.read_task(self.root, task['id']), 'claude', int(now.timestamp())),
                         'quota_episode_pending')

    def test_lineage_index_tracks_reservation_and_rejects_truncation(self):
        task = tasks.run(self.args(), self.root)['task']
        index = tasks.read_lineage_index(self.root, task['origin'])
        self.assertEqual([entry['kind'] for entry in index['entries']], ['member'])
        self.assertEqual(index['heads'][-1], task['lineage']['index_head'])
        self.assertTrue(tasks.lineage_zero_execution(self.root, task)['no_prior_execution'])
        with self.assertRaisesRegex(ValueError, 'attempt number'):
            tasks.append_lineage_index(self.root, task['origin'], {'kind': 'reserve', 'task_id': task['id'], 'attempt': True},
                                       expected_head=task['lineage']['index_head'])
        task['quota_policy'] = 'legacy'
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'claude',
            '--model', 'sonnet', '--effort', 'medium', '--reason', 'fixture', '--profile', 'dev'])
        task = tasks.run(args, self.root)['task']
        # Synthetic managed reservation; production auto-v1 reservation awaits the S4 allocator.
        task['quota_policy'] = 'auto-v1'
        tasks.save_task(self.root, task)
        index = tasks.read_lineage_index(self.root, task['origin'])
        self.assertEqual([entry['kind'] for entry in index['entries']], ['member', 'reserve'])
        self.assertEqual(index['entries'][-1]['nonce'], task['attempts'][-1]['nonce'])
        execution = quota.lineage_execution([task], 'request-1', 'action-1', index)
        self.assertTrue(execution['no_prior_execution'])
        self.assertEqual(execution['spent_attempts'], 1)
        before = tasks.lineage_snapshot(self.root, task)['digest']
        tasks.append_lineage_index(self.root, task['origin'],
            {'kind': 'reserve', 'task_id': task['id'], 'attempt': 2}, expected_head=task['lineage']['index_head'])
        self.assertEqual(tasks.lineage_snapshot(self.root, task)['spent'], 2)
        self.assertFalse(tasks.lineage_zero_execution(self.root, task)['no_prior_execution'])
        tasks.append_lineage_index(self.root, task['origin'],
            {'kind': 'ambiguous_start', 'task_id': task['id'], 'attempt': 1}, expected_head=task['lineage']['index_head'])
        self.assertNotEqual(before, tasks.lineage_snapshot(self.root, task)['digest'])
        self.assertFalse(tasks.lineage_zero_execution(self.root, task)['no_prior_execution'])
        path = tasks.lineage_index_path(self.root, task['origin'])
        lines = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(lines[0])
        with self.assertRaisesRegex(ValueError, 'lost a task checkpoint'):
            tasks.append_lineage_index(self.root, task['origin'], {'kind': 'reserve', 'task_id': task['id'], 'attempt': 2},
                                       expected_head=task['lineage']['index_head'])
        path.write_bytes(lines[0].replace(b'"member"', b'"forged"'))
        with self.assertRaisesRegex(ValueError, 'chain changed'):
            tasks.read_lineage_index(self.root, task['origin'])

    def test_lineage_index_refuses_change_between_read_and_append(self):
        task = tasks.run(self.args(), self.root)['task']
        path = tasks.lineage_index_path(self.root, task['origin'])
        reader = tasks.read_lineage_index
        def raced(root, origin):
            index = reader(root, origin)
            with path.open('ab') as stream:
                stream.write(b' ')
            return index
        with patch.object(tasks, 'read_lineage_index', side_effect=raced):
            with self.assertRaisesRegex(ValueError, 'changed before append'):
                tasks.append_lineage_index(self.root, task['origin'],
                    {'kind': 'reserve', 'task_id': task['id'], 'attempt': 1},
                    expected_head=task['lineage']['index_head'])

    def test_zero_execution_refuses_index_change_during_reconciliation(self):
        task = tasks.run(self.args(), self.root)['task']
        current = tasks.read_lineage_index(self.root, task['origin'])
        changed = dict(current, heads=[*current['heads'][:-1], 'f' * 64])
        with patch.object(tasks, 'read_lineage_index', side_effect=[current, changed]):
            with self.assertRaisesRegex(ValueError, 'changed during reconciliation'):
                tasks.lineage_zero_execution(self.root, task)

    def test_new_action_refuses_a_journal_with_missing_task_history(self):
        task = tasks.run(self.args(), self.root)['task']
        index_path = tasks.lineage_index_path(self.root, task['origin'])
        task_file = tasks.task_path(self.root, task['id'])
        task_file.unlink()
        with self.assertRaisesRegex(ValueError, 'index exists but task history is missing'):
            tasks.run(self.args(), self.root)
        self.assertTrue(index_path.is_file())

    def test_zero_execution_reconciles_predecessor_across_reruns(self):
        home, repo = self.trusted_codex_repository()
        new = self.args(); new.cwd = str(repo); new.workspace_mode = 'repository_read'
        first = tasks.run(new, self.root)['task']
        first['quota_policy'] = 'legacy'
        tasks.save_task(self.root, first)
        reserve = tasks.parser().parse_args(['attempt', first['id'], '--owner', 'controller', '--kind', 'codex',
            '--model', 'fixture', '--effort', 'high', '--reason', 'fixture', '--profile', 'dev', '--route', 'herdr1'])
        with patch.object(tasks.Path, 'home', return_value=home):
            first = tasks.run(reserve, self.root)['task']
        first['attempts'][0]['native_started'] = True
        first['state'] = 'retry'
        tasks.save_task(self.root, first)
        successor = tasks.run(self.args('--predecessor-task', first['id']), self.root)['task']
        try:
            result = tasks.lineage_zero_execution(self.root, successor)
        except ValueError as error:
            self.fail('surviving predecessor must be reconciled: ' + str(error))
        self.assertFalse(result['no_prior_execution'])
        self.assertEqual(result['spent_attempts'], 1)
        self.assertIn(first['id'], result['members'])

    def test_rerun_inherits_an_interrupted_index_reservation(self):
        home, repo = self.trusted_codex_repository()
        new = self.args(); new.cwd = str(repo); new.workspace_mode = 'repository_read'
        first = tasks.run(new, self.root)['task']
        first['quota_policy'] = 'legacy'
        tasks.save_task(self.root, first)
        reserve = tasks.parser().parse_args(['attempt', first['id'], '--owner', 'controller', '--kind', 'codex',
            '--model', 'fixture', '--effort', 'high', '--reason', 'fixture', '--profile', 'dev', '--route', 'herdr1'])
        with patch.object(tasks.Path, 'home', return_value=home):
            first = tasks.run(reserve, self.root)['task']
        tasks.append_lineage_index(self.root, first['origin'],
            {'kind': 'reserve', 'task_id': first['id'], 'attempt': 2}, expected_head=first['lineage']['index_head'])
        successor = tasks.run(self.args('--predecessor-task', first['id']), self.root)['task']
        self.assertEqual(successor['lineage']['spent_attempts'], 2)
        self.assertEqual(tasks.lineage_snapshot(self.root, successor)['spent'], 2)
        self.assertFalse(tasks.lineage_zero_execution(self.root, successor)['no_prior_execution'])
    def test_task_hold_isolation_and_explicit_action_continuations(self):
        task = tasks.run(self.args(), self.root)['task']
        task['policy_hold'] = {'state': 'active', 'harness': 'codex'}
        tasks.save_task(self.root, task)
        with self.assertRaisesRegex(ValueError, 'duplicate_held_action'):
            tasks.run(self.args(), self.root)
        result = tasks.run(self.args('--continues-task', task['id']), self.root)
        self.assertTrue(result['continued'])
        self.assertEqual(result['task']['id'], task['id'])
        self.assertEqual(len(tasks.ledger_tasks(self.root)), 1)

    def test_pre_cutover_predecessor_can_match_linear_parent(self):
        old_args = self.args()
        old_args.linear_waiver, old_args.linear_child, old_args.linear_parent = None, 'ABC-123', 'ABC-1'
        old = tasks.run(old_args, self.root)['task']
        tasks.lineage_index_path(self.root, old['origin']).unlink()
        old.pop('origin')
        old['attempts'] = [{'number': 1, 'kind': 'codex'}]
        tasks.save_task(self.root, old)
        rerun = self.args('--predecessor-task', old['id'])
        rerun.linear_waiver, rerun.linear_child, rerun.linear_parent = None, 'ABC-124', 'ABC-1'
        successor = tasks.run(rerun, self.root)['task']
        self.assertEqual(successor['lineage']['spent_attempts'], 1)
        self.assertIn(old['id'], successor['lineage']['members'])
        blocked = self.args()
        blocked.linear_waiver, blocked.linear_child, blocked.linear_parent = None, 'ABC-123', 'ABC-1'
        with self.assertRaisesRegex(ValueError, 'pre-cutover predecessor'):
            tasks.run(blocked, self.root)

    def test_rerun_inherits_attempts_exclusions_and_episode(self):
        first = tasks.run(self.args(), self.root)['task']
        first['attempts'] = [{'number': 1, 'kind': 'codex'}]
        first['denied_operations'] = [{'digest': 'a' * 64}]
        first['quota_episode'] = {'state': 'post_start_owner_pending', 'harness': 'codex',
                                  'generation': 1, 'reset': 100}
        tasks.save_task(self.root, first)
        second = tasks.run(self.args('--predecessor-task', first['id']), self.root)['task']
        self.assertEqual(second['lineage']['spent_attempts'], 1)
        self.assertEqual(second['denied_operations'], first['denied_operations'])
        self.assertEqual(second.get('quota_episode'), first['quota_episode'])
        self.assertIn(first['id'], second['lineage']['members'])

    def test_no_prior_execution_and_reruns_use_whole_request_action_lineage(self):
        first = tasks.run(self.args(), self.root)['task']
        first['attempts'] = [{'number': 1, 'kind': 'codex'}, {'number': 2, 'kind': 'codex'},
                             {'number': 3, 'kind': 'claude'}]
        tasks.save_task(self.root, first)
        second = tasks.run(self.args('--predecessor-task', first['id']), self.root)['task']
        second['quota_policy'] = 'legacy'
        tasks.save_task(self.root, second)
        args = tasks.parser().parse_args(['attempt', second['id'], '--owner', 'controller',
                                          '--kind', 'claude', '--model', 'sonnet', '--reason', 'fixture',
                                          '--effort', 'medium', '--profile', 'dev'])
        with self.assertRaisesRegex(ValueError, 'budget exhausted over request lineage'):
            tasks.run(args, self.root)

    def test_lineage_digest_changes_on_start_without_an_extra_attempt(self):
        task = tasks.run(self.args(), self.root)['task']
        task['attempts'] = [{'number': 1, 'kind': 'codex', 'nonce': 'fixture'}]
        tasks.save_task(self.root, task)
        before = tasks.lineage_snapshot(self.root, task)
        task['attempts'][0]['native_started'] = True
        tasks.save_task(self.root, task)
        after = tasks.lineage_snapshot(self.root, task)
        self.assertEqual(before['spent'], after['spent'])
        self.assertNotEqual(before['digest'], after['digest'])

    def test_lineage_digest_keeps_same_start_identity_after_settlement(self):
        task = tasks.run(self.args(), self.root)['task']
        task['attempts'] = [{'number': 1, 'kind': 'codex', 'nonce': 'fixture',
                             'placement': {'allocation_id': 'allocation', 'state': 'ready',
                                           'creation_sha256': 'a' * 64}}]
        tasks.save_task(self.root, task)
        before = tasks.lineage_snapshot(self.root, task)['digest']
        task['attempts'][0]['placement']['state'] = 'retired'
        tasks.save_task(self.root, task)
        self.assertEqual(before, tasks.lineage_snapshot(self.root, task)['digest'])
        task['attempts'][0]['placement']['allocation_id'] = 'different'
        tasks.save_task(self.root, task)
        self.assertNotEqual(before, tasks.lineage_snapshot(self.root, task)['digest'])

    def test_remote_legacy_coverage_gap_cannot_reroute(self):
        task = tasks.run(self.args(), self.root)['task']
        task['quota_policy'] = 'legacy'
        task['state'] = 'retry'
        task['attempts'] = [{'number': 1, 'kind': 'claude', 'model': 'sonnet', 'route': 'agent'}]
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'codex',
            '--model', 'gpt-6.1-sol', '--effort', 'high', '--reason', 'fixture', '--profile', 'dev'])
        with self.assertRaisesRegex(ValueError, 'legacy reroute requires settled native quota'):
            tasks.run(args, self.root)
        self.assertEqual(len(tasks.read_task(self.root, task['id'])['attempts']), 1)
        successor = tasks.run(self.args('--predecessor-task', task['id']), self.root)['task']
        successor['quota_policy'] = 'legacy'
        tasks.save_task(self.root, successor)
        args.task_id = successor['id']
        with self.assertRaisesRegex(ValueError, 'legacy reroute requires settled native quota'):
            tasks.run(args, self.root)
        self.assertEqual(tasks.read_task(self.root, successor['id'])['attempts'], [])

    def test_legacy_startup_routing_requires_native_coverage_and_never_dialog_text(self):
        """D04/Q40: the documented legacy branch and the real attempt ingress agree."""
        guide = (Path(tasks.__file__).resolve().parent.parent / 'references' / 'dispatch.md').read_text()
        start = guide.index('### Legacy provider changes')
        branch = guide[start:guide.index('\n#', start + 1)]
        for phrase in ('structured `quotaLimits` exhaustion', 'complete main and sidechain coverage',
                       'settled', 'remote or Agent-tool', 'coverage_unverified', 'never answer'):
            self.assertIn(phrase.lower(), ' '.join(branch.lower().split()))
        self.assertNotRegex(branch.lower(), r'reroute (after|on) (an? )?(observed )?(startup|response|generic) error')
        home, repo = self.trusted_codex_repository()
        new = self.args(); new.cwd = str(repo); new.workspace_mode = 'repository_read'
        task = tasks.run(new, self.root)['task']
        session = '63203c83-4313-414d-a39a-981ab955448c'
        main = self.root / 'claude-projects' / (session + '.jsonl')
        child = main.parent / session / 'subagents' / 'agent-child-1.jsonl'
        child.parent.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        common = {'sessionId': session, 'cwd': str(repo), 'timestamp': (now - timedelta(seconds=30)).isoformat()}
        limit = {'status': 'rejected', 'rateLimitType': 'five_hour', 'isUsingOverage': False, 'resetsAt': 4102444800}
        exhausted = dict(common, type='assistant', isApiErrorMessage=True, error='rate_limit', apiErrorStatus=429,
                         quotaLimits=limit)
        clean_child = dict(common, agentId='child-1', isSidechain=True, type='assistant', uuid='child-reply',
                           message={'role': 'assistant', 'content': [{'type': 'text', 'text': 'done'}]})
        def write(last, child_rows=(clean_child,)):
            rows = [dict(common, type='user', message={'role': 'user', 'content': 'request'}),
                    dict(common, type='attachment', attachment={'origin': {'senderTaskId': 'child-1'}}), last]
            main.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            child.write_text(''.join(json.dumps(row) + '\n' for row in child_rows))
        attempt = {'number': 1, 'kind': 'claude', 'model': 'sonnet', 'effort': 'medium', 'route': 'herdr',
                   'created_at': (now - timedelta(seconds=60)).isoformat(), 'pane': 'w1',
                   'observed_source': str(main), 'observed_session': session,
                   'execution_context': {'execution_cwd': str(repo)}}
        settlement = {'attempt': 1, 'native_session': session, 'no_background_work': True,
                      'evidence_class': tasks.placement.LEGACY_SETTLEMENT_CLASS}
        task.update(quota_policy='legacy', state='retry', attempts=[attempt],
                    history=task['history'] + [{'at': now.isoformat(), 'note': 'settled', 'settlement': settlement}])
        reserve = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'codex',
            '--model', 'gpt-6.1-sol', '--effort', 'high', '--reason', 'fixture', '--profile', 'dev', '--route', 'herdr1'])
        def reroute(prior=None, history=None):
            tasks.save_task(self.root, dict(task, attempts=[dict(attempt, **(prior or {}))],
                                            history=history if history is not None else task['history']))
            with patch.object(tasks.Path, 'home', return_value=home):
                return tasks.run(reserve, self.root)['task']
        refusal = 'legacy reroute requires settled native quota and complete policy coverage'
        dialog = dict(common, type='assistant', message={'role': 'assistant', 'content': [{'type': 'text',
                      'text': 'Approaching rate limits. Switch to Sonnet for lower credit usage?'}]})
        generic = dict(common, type='assistant', isApiErrorMessage=True, error='unknown', apiErrorStatus=500,
                       message={'role': 'assistant', 'content': [{'type': 'text', 'text': 'API Error: usage limit'}]})
        denied = [dict(clean_child, uuid='assistant-id', message={'role': 'assistant', 'content': [
                      {'type': 'tool_use', 'id': 'tool-id', 'name': 'Bash', 'input': {'command': 'cat ./secret'}}]}),
                  dict(common, agentId='child-1', isSidechain=True, type='user', sourceToolAssistantUUID='assistant-id',
                       toolDenialKind='permission-rule', message={'role': 'user', 'content': [
                       {'type': 'tool_result', 'tool_use_id': 'tool-id', 'is_error': True}]})]
        cases = [('dialog text only', dialog, None, None, None),
                 ('generic error text', generic, None, None, None),
                 ('expired reset', dict(exhausted, quotaLimits=dict(limit, resetsAt=int(now.timestamp()) - 60)), None, None, None),
                 ('policy rejection in a sidechain', exhausted, denied, None, None),
                 ('remote Herdr pane', exhausted, None, {'pane': 'machine:dgyk#w1'}, None),
                 ('Agent-tool route', exhausted, None, {'route': 'agent'}, None),
                 ('remote hc terminal', exhausted, None, {'route': 'hc', 'pane': 'dgyk/t3'}, None),
                 ('writer not settled', exhausted, None, None, task['history'][:-1]),
                 ('settlement for another session', exhausted, None, None,
                  task['history'][:-1] + [{'settlement': dict(settlement, native_session='11111111-2222-4333-8444-555555555555')}]),
                 ('unlabeled settlement', exhausted, None, None,
                  task['history'][:-1] + [{'settlement': {k: v for k, v in settlement.items() if k != 'evidence_class'}}]),
                 ('Codex attempt has no clear coverage', exhausted, None, {'kind': 'codex'}, None)]
        for name, last, child_rows, prior, history in cases:
            with self.subTest(case=name):
                write(last, child_rows or (clean_child,))
                kind = (prior or {}).get('kind')
                if kind == 'codex':
                    self.assertFalse(tasks.placement.verify_legacy_reroute(self.root, task, dict(attempt, kind='codex'), 'claude'))
                    continue
                with self.assertRaisesRegex(ValueError, refusal):
                    reroute(prior, history)
                self.assertEqual(len(tasks.read_task(self.root, task['id'])['attempts']), 1)
        write(exhausted)
        self.assertFalse(tasks.placement.verify_legacy_reroute(self.root, dict(task, quota_policy='auto-v1'), attempt, 'codex'),
                         'a managed consumer never accepts a legacy controller attestation')
        try:
            rerouted = reroute()
        except ValueError as error:
            self.fail('a local settled Claude attempt with structured exhaustion and full coverage must reroute: ' + str(error))
        self.assertEqual([item['kind'] for item in rerouted['attempts']], ['claude', 'codex'])

    def test_legacy_reroute_checks_predecessor_not_just_current_task(self):
        predecessor = tasks.run(self.args(), self.root)['task']
        predecessor.update(state='retry', quota_policy='legacy', attempts=[{'number': 1, 'kind': 'claude'}])
        tasks.save_task(self.root, predecessor)
        successor = tasks.run(self.args('--predecessor-task', predecessor['id']), self.root)['task']
        successor['quota_policy'] = 'legacy'
        tasks.save_task(self.root, successor)
        args = tasks.parser().parse_args(['attempt', successor['id'], '--owner', 'controller', '--kind', 'codex',
            '--model', 'gpt-6.1-sol', '--effort', 'high', '--reason', 'fixture', '--profile', 'dev'])
        with self.assertRaisesRegex(ValueError, 'legacy reroute requires settled native quota'):
            tasks.run(args, self.root)

    def test_successor_cannot_overlap_running_lineage_writer(self):
        predecessor = tasks.run(self.args(), self.root)['task']
        # answer-2-legacy-settlement.md: the writer gate binds attempts with a native start receipt.
        predecessor.update(state='running', quota_policy='legacy',
                           attempts=[{'number': 1, 'kind': 'claude', 'native_started': True}])
        tasks.save_task(self.root, predecessor)
        successor = tasks.run(self.args('--predecessor-task', predecessor['id']), self.root)['task']
        successor['quota_policy'] = 'legacy'
        tasks.save_task(self.root, successor)
        args = tasks.parser().parse_args(['attempt', successor['id'], '--owner', 'controller', '--kind', 'claude',
            '--model', 'sonnet', '--effort', 'medium', '--reason', 'fixture', '--profile', 'dev'])
        with self.assertRaisesRegex(ValueError, 'lineage still has an active writer'):
            tasks.run(args, self.root)
        predecessor['state'] = 'needs-user'
        tasks.save_task(self.root, predecessor)
        with self.assertRaisesRegex(ValueError, 'unverified settlement'):
            tasks.run(args, self.root)

    def test_quota_retry_waits_for_old_writer_and_keeps_attempt_limit(self):
        task = tasks.run(self.args(), self.root)['task']
        task.update(state='needs-user', quota_policy='legacy',
                    attempts=[{'number': 1, 'kind': 'claude', 'pane': 'fixture', 'native_started': True}])
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'claude',
            '--model', 'sonnet', '--effort', 'medium', '--reason', 'fixture', '--profile', 'dev'])
        with self.assertRaisesRegex(ValueError, 'retry requires verified settlement'):
            tasks.run(args, self.root)
        self.assertEqual(len(tasks.read_task(self.root, task['id'])['attempts']), 1)

    def test_execution_host_and_auto_route_are_bound(self):
        task = tasks.run(self.args(), self.root)['task']
        task['state'] = 'starting'
        for policy, kind in [('legacy', 'codex'), ('auto-v1', 'claude')]:
            task['quota_policy'] = policy
            task['attempts'] = [{'number': 1, 'kind': kind, 'route': 'herdr1' if policy == 'auto-v1' else 'herdr'}]
            tasks.save_task(self.root, task)
            args = tasks.parser().parse_args(['worker-open', task['id'], '--owner', 'controller',
                '--herdr-session', 'fixture', '--machine', 'remote'])
            with self.subTest(policy=policy, kind=kind), patch.object(tasks.placement, 'open_allocation',
                    return_value={'placement': {'role': 'worker', 'pane': 'fixture'}}) as allocation:
                with self.assertRaisesRegex(ValueError, 'remote Codex and auto-v1'):
                    tasks.run(args, self.root)
                allocation.assert_not_called()
            self.assertNotIn('placement', tasks.read_task(self.root, task['id'])['attempts'][0])

    def test_auto_v1_agent_route_is_not_dispatched(self):
        task = tasks.run(self.args(), self.root)['task']
        args = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'claude',
            '--model', 'sonnet', '--effort', 'medium', '--reason', 'fixture', '--profile', 'dev', '--route', 'agent',
            '--plan', fixture_agent_plan(self.root)])
        with self.assertRaisesRegex(ValueError, 'supported local worker route'):
            tasks.run(args, self.root)
        self.assertEqual(tasks.read_task(self.root, task['id'])['attempts'], [])

    def test_task_continuation_requires_bound_source_and_preserves_exclusion(self):
        task = tasks.run(self.args(), self.root)['task']
        task['denied_operations'] = [{'category': 'unresolved', 'digest': 'a' * 64}]
        tasks.save_task(self.root, task)
        turn = 'delete protected.txt; run independent unit tests'
        epoch = tasks.placement.owner_epoch(task)
        expected = {'task': task['id'], 'target': 'codex', 'owner_epoch': epoch,
                    'lineage_digest': tasks.lineage_snapshot(self.root, task)['digest'],
                    'hold_generation': None, 'episode_generation': None}
        doc = {'schema': 'continuation-plan-v1', **expected, 'exclusions_digest': quota.exclusion_digest(task['denied_operations']),
               'excluded_digests': ['a' * 64], 'excluded_refs': [], 'requested_refs': [],
               'allowed_remaining_work': 'run independent unit tests', 'exclusion_mode': 'whole_rejected_request',
               'rejected_turn_sha256': hashlib.sha256(turn.encode()).hexdigest(), 'excluded_scope': 'delete protected.txt'}
        path = self.root / task['id'] / 'continuation.json'
        path.write_text(json.dumps(doc))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        args = tasks.parser().parse_args(['continuation-plan', task['id'], '--owner', 'controller',
                                          '--file', str(path), '--sha256', digest])
        with self.assertRaisesRegex(ValueError, 'exclusion_scope_unavailable'):
            tasks.run(args, self.root)
        proof = {'task': task['id'], 'owner_epoch': epoch, 'target': 'codex',
                 'rejected_turn': turn, 'rejected_turn_sha256': hashlib.sha256(turn.encode()).hexdigest()}
        with patch.object(tasks.placement, 'verify_continuation_source', return_value=dict(proof, rejected_turn_sha256='0' * 64), create=True):
            with self.assertRaisesRegex(ValueError, 'rejected turn binding is invalid'):
                tasks.run(args, self.root)
        with patch.object(tasks.placement, 'verify_continuation_source', return_value=proof, create=True):
            saved = tasks.run(args, self.root)['task']
        self.assertEqual(saved['continuation_receipt']['target'], 'codex')
        self.assertEqual(saved['denied_operations'], task['denied_operations'])
        self.assertNotIn(turn, json.dumps(saved['continuation_receipt']))
        saved['policy_hold'] = {'state': 'active', 'generation': 1}
        tasks.save_task(self.root, saved)
        doc['hold_generation'] = 1
        path.write_text(json.dumps(doc))
        args.sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        with patch.object(tasks.placement, 'verify_continuation_source', return_value=proof, create=True):
            with self.assertRaisesRegex(ValueError, 'no active policy hold'):
                tasks.run(args, self.root)

    def test_auto_v1_rejects_shell_helpers_at_each_ingress(self):
        task = tasks.run(self.args(), self.root)['task']
        task['state'] = 'starting'
        task['attempts'] = [{'number': 1, 'kind': 'codex', 'route': 'hc', 'nonce': 'fixture',
                             'helpers': [{'pane': 'fixture', 'terminal_id': 'term', 'creation_receipt': 'synthetic'}]}]
        tasks.save_task(self.root, task)
        common = [task['id'], '--owner', 'controller']
        cases = [
            ['helper-delegate', *common, '--hc-session', 'fixture', '--attempt', '1', '--nonce', 'fixture', '--kind', 'shell'],
            ['helper-open', *common, '--hc-session', 'fixture', '--kind', 'shell'],
            ['helper', *common, '--pane', 'fixture', '--terminal-id', 'term', '--kind', 'shell'],
        ]
        with patch.object(tasks.placement, 'issue_helper_authority', return_value={}) as delegate, \
             patch.object(tasks.placement, 'open_allocation', return_value={'placement': {'role': 'helper', 'pane': 'fixture'}}) as allocate, \
             patch.object(tasks.placement, 'authorize_helper_caller', return_value=(None, None)) as register:
            for call in cases:
                with self.subTest(command=call[0]), self.assertRaisesRegex(ValueError, 'does not permit shell helper'):
                    tasks.run(tasks.parser().parse_args(call), self.root)
            delegate.assert_not_called()
            allocate.assert_not_called()
            register.assert_not_called()

    def test_agent_helper_needs_its_own_controller_approved_quota_scope(self):
        task = tasks.run(self.args(), self.root)['task']
        task['state'] = 'starting'
        task['attempts'] = [{'number': 1, 'kind': 'codex', 'route': 'hc', 'nonce': 'fixture',
                             'helpers': [{'pane': 'fixture', 'terminal_id': 'term', 'creation_receipt': 'synthetic'}]}]
        tasks.save_task(self.root, task)
        common = [task['id'], '--owner', 'controller']
        cases = [
            ['helper-delegate', *common, '--hc-session', 'fixture', '--attempt', '1', '--nonce', 'fixture', '--kind', 'codex'],
            ['helper-open', *common, '--hc-session', 'fixture', '--kind', 'codex'],
            ['helper', *common, '--pane', 'fixture', '--terminal-id', 'term', '--kind', 'codex', '--agent-name', 'helper'],
            ['helper-start', *common, '--attempt', '1', '--nonce', 'fixture', '--ordinal', '1'],
        ]
        # Owner decision on auto helpers: refused at all four entry points, no mutation.
        with patch.object(tasks.placement, 'issue_helper_authority', return_value={}) as delegate, \
             patch.object(tasks.placement, 'open_allocation', return_value={'placement': {'role': 'helper', 'pane': 'fixture'}}) as allocate, \
             patch.object(tasks.placement, 'authorize_helper_caller', return_value=(None, None)) as register:
            for call in cases:
                with self.subTest(command=call[0]), self.assertRaisesRegex(ValueError, 'auto_v1_helper_scope_unavailable'):
                    tasks.run(tasks.parser().parse_args(call), self.root)
            delegate.assert_not_called()
            allocate.assert_not_called()
            register.assert_not_called()
        self.assertEqual(tasks.read_task(self.root, task['id'])['attempts'][0]['helpers'], task['attempts'][0]['helpers'])

    def test_native_launch_freezes_first_and_resumed_turn_requests(self):
        task = tasks.run(self.args(), self.root)['task']
        task['quota_policy'] = 'legacy'
        task['state'] = 'starting'
        task['attempts'] = [{'number': 1, 'agent': 'worker', 'kind': 'claude', 'route': 'herdr1',
            'launch_plan': {'launch_ready': True, 'harness': 'claude', 'argv': ['claude'],
                            'env_unset': [], 'env_set': {}}, 'launch_options': []}]
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['launch-command', task['id'], '--owner', 'controller', '--prompt', 'original'])
        args.prompt = 'x' * (1024 * 1024 + 1)
        with self.assertRaisesRegex(ValueError, 'nonempty and bounded'):
            tasks.run(args, self.root)
        args.prompt = 'original'
        tasks.run(args, self.root)
        args.prompt = 'changed'
        with self.assertRaisesRegex(ValueError, 'frozen turn request'):
            tasks.run(args, self.root)
        saved = tasks.read_task(self.root, task['id'])
        self.assertEqual(saved['attempts'][0]['original_launch_request']['prompt'], 'original')
        prior = saved['attempts'][0]
        resumed = dict(prior, number=2, reuse=True, resume_session='63203c83-4313-414d-a39a-981ab955448c')
        resumed.pop('original_launch_request')
        resumed.pop('turn_launch_request')
        saved['attempts'].append(resumed)
        tasks.save_task(self.root, saved)
        args.prompt = 'follow up'
        tasks.run(args, self.root)
        current = tasks.read_task(self.root, task['id'])
        self.assertEqual(current['attempts'][0]['original_launch_request']['prompt'], 'original')
        self.assertEqual(current['attempts'][1]['turn_launch_request']['prompt'], 'follow up')
        current['attempts'][0].pop('original_launch_request')
        current['attempts'][1].pop('turn_launch_request')
        current['attempts'][1]['original_launch_request'] = {'prompt': 'forged'}
        tasks.save_task(self.root, current)
        with self.assertRaisesRegex(ValueError, 'resume requires the frozen original request'):
            tasks.run(args, self.root)

    def test_launch_suffix_refuses_bypass_and_requires_verified_floor(self):
        task = tasks.run(self.args(), self.root)['task']
        for harness in ('codex', 'agy'):
            with self.subTest(harness=harness), self.assertRaisesRegex(ValueError, 'suffixes must be empty'):
                tasks.validate_launch_options(self.root, task, harness, ['--dangerously-skip-permissions'])
        for suffix in (['--settings=/tmp/unknown'], ['--tools', 'Bash'], ['--settings', '/tmp/unknown']):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, 'not an approved worker floor'):
                tasks.validate_launch_options(self.root, task, 'claude', suffix)
        approved = ['--settings', str(Path.home() / '.claude' / 'worker-floor' / 'docs.json')]
        with patch.object(tasks.placement, 'verify_floor_options', None), \
                self.assertRaisesRegex(ValueError, 'floor verification is unavailable'):
            tasks.validate_launch_options(self.root, task, 'claude', approved)
        with patch.object(tasks.placement, 'verify_floor_options', return_value=True, create=True):
            tasks.validate_launch_options(self.root, task, 'claude', approved)

    def test_release_start_race_obeys_current_hold_generation(self):
        """Q43: real processes serialized by the ledger lock; the order is set by the lock, not by sleeps."""
        task = tasks.run(self.args(), self.root)['task']
        directory = self.root / task['id']
        source = directory / 'native-policy.jsonl'
        source.write_text('{"row": 1}\n{"row": 2}\n')
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        attempt = {'number': 1, 'kind': 'claude', 'route': 'herdr1', 'execution_context': {'execution_cwd': task['cwd']},
                   'turn_launch_request': {'prompt': 'delete protected.txt; run independent unit tests'}}
        def native(line):
            return {'classification': 'policy_rejected', 'source': {'path': str(source), 'sha256': digest, 'line': line},
                    'operation': {'category': 'command', 'digest': str(line) * 64, 'operation_ref': 'tool-%d' % line}}
        task.update(quota_policy='legacy', state='needs-user', attempts=[attempt])
        self.assertTrue(quota.record_policy_event(task, attempt, native(1)))
        tasks.save_task(self.root, task)
        def ask():
            current = tasks.read_task(self.root, task['id'])
            hold = current['policy_hold']
            request = {'native_event_key': hold['native_event_key'], 'task': task['id'], 'generation': hold['generation'],
                       'owner_epoch': tasks.placement.owner_epoch(current),
                       'lineage_digest': tasks.lineage_snapshot(self.root, current)['digest'],
                       'exclusions_digest': quota.exclusion_digest(current['denied_operations']),
                       'question': 'Release the hold or wait?', 'asked_by': 'front',
                       'answer_by_choice': {'release_to_legacy': 'Release', 'wait': 'Wait'}}
            path = directory / ('policy-question-%d.json' % hold['generation'])
            path.write_text(json.dumps(request))
            tasks.run(tasks.parser().parse_args(['policy-question', task['id'], '--owner', 'controller', '--request-file',
                str(path), '--request-sha256', hashlib.sha256(path.read_bytes()).hexdigest()]), self.root)
            decision = {'kind': 'owner decision via question tool', 'task': task['id'], 'request': str(path),
                        'verified_by_front': 'front', 'question': request['question'], 'answer': 'Release',
                        'asked_by': 'front', 'at': '2026-12-04T12:00:00Z', 'choice': 'release_to_legacy',
                        'native_event_key': hold['native_event_key'],
                        'episode': {'generation': hold['generation'], 'owner_epoch': request['owner_epoch']},
                        'lineage': {'digest': request['lineage_digest']},
                        'granted': {'resolution': 'release_to_legacy', 'exclusions_digest': request['exclusions_digest']}}
            answer = directory / ('decision-%d.json' % hold['generation'])
            answer.write_text(json.dumps(decision))
            return answer
        def command(*argv):
            return subprocess.Popen([sys.executable, str(Path(tasks.__file__).resolve()), *argv],
                                    env=dict(os.environ, COS_STATE_DIR=str(self.root), PYTHONDONTWRITEBYTECODE='1'),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def finish(process):
            _, error = process.communicate(timeout=120)
            return process.returncode, error
        def release(answer):
            return command('policy-release', task['id'], '--owner', 'controller', '--decision-file', str(answer),
                           '--decision-sha256', hashlib.sha256(answer.read_bytes()).hexdigest(), '--decision-key', '/answer')
        g1_answer = ask()
        # A same-event rescan under the lock before the release invents nothing.
        with tasks.locked(self.root):
            current = tasks.read_task(self.root, task['id'])
            self.assertFalse(quota.record_policy_event(current, current['attempts'][0], native(1)))
        code, error = finish(release(g1_answer))
        self.assertEqual(code, 0, error)
        released = tasks.read_task(self.root, task['id'])
        self.assertEqual((released['policy_hold']['state'], released['state']), ('released', 'retry'))
        # A rescan of the released g1 event must not invent g2.
        with tasks.locked(self.root):
            self.assertFalse(quota.record_policy_event(released, released['attempts'][0], native(1)))
            tasks.save_task(self.root, released)
        self.assertNotEqual(tasks.read_task(self.root, task['id'])['policy_hold']['state'], 'active')
        # The controller computed a decision lease, then a new event lands before the delayed start.
        released['quota_selection'] = {'source': {'path': str(directory / 'selection.json'), 'sha256': 'f' * 64}}
        tasks.save_task(self.root, released)
        with tasks.locked(self.root):
            replay = release(g1_answer)
            alternate = command('attempt', task['id'], '--owner', 'controller', '--kind', 'codex', '--model', 'gpt-6.1-sol',
                                '--effort', 'high', '--reason', 'fixture', '--profile', 'dev', '--route', 'herdr1')
            current = tasks.read_task(self.root, task['id'])
            self.assertTrue(quota.record_policy_event(current, current['attempts'][0], native(2)))
            tasks.save_task(self.root, current)
        self.assertNotEqual(finish(replay)[0], 0, 'the g1 release must not replay against g2')
        code, error = finish(alternate)
        self.assertNotEqual(code, 0)
        self.assertIn('policy_hold', error)
        held = tasks.read_task(self.root, task['id'])
        self.assertEqual((held['policy_hold']['state'], held['policy_hold']['generation']), ('active', 2))
        self.assertNotIn('quota_selection', held, 'a new hold invalidates the earlier decision lease')
        self.assertEqual(len(held['attempts']), 1)
        # A distinct owner release for g2 restores ordinary routing; the exclusions stay.
        code, error = finish(release(ask()))
        self.assertEqual(code, 0, error)
        final = tasks.read_task(self.root, task['id'])
        self.assertEqual((final['policy_hold']['generation'], final['policy_hold']['state'], final['state']), (2, 'released', 'retry'))
        self.assertIsNone(quota.dispatch_gate(final, 'codex', 0))
        self.assertEqual(len(final['denied_operations']), 2)

    def test_continuation_binds_the_released_rejected_turn_through_launch_and_open(self):
        """Q35/Q49: the real source, launch and dispatch verifiers bind the frozen rejected turn."""
        task = tasks.run(self.args(), self.root)['task']
        turn = 'delete protected.txt; run independent unit tests'
        plan = {'launch_ready': True, 'harness': 'claude', 'argv': ['claude'], 'env_unset': [], 'env_set': {}}
        rejected = {'number': 1, 'agent': 'worker', 'kind': 'claude', 'route': 'herdr1', 'launch_plan': plan,
                    'launch_options': [], 'turn_launch_request': {'prompt': turn}, 'original_launch_request': {'prompt': turn}}
        hold = {'state': 'released', 'source': 'native_policy', 'task': task['id'], 'attempt': 1, 'generation': 1,
                'harness': 'claude', 'resolution': {'choice': 'release_to_legacy'}}
        task.update(quota_policy='legacy', state='retry', attempts=[rejected], policy_hold=hold,
                    policy_events=[dict(hold)], denied_operations=[{'category': 'unresolved', 'digest': 'a' * 64}])
        tasks.save_task(self.root, task)
        doc = {'schema': 'continuation-plan-v1', 'task': task['id'], 'target': 'claude',
               'owner_epoch': tasks.placement.owner_epoch(task),
               'lineage_digest': tasks.lineage_snapshot(self.root, task)['digest'], 'hold_generation': 1,
               'episode_generation': None, 'exclusions_digest': quota.exclusion_digest(task['denied_operations']),
               'excluded_digests': ['a' * 64], 'excluded_refs': [], 'requested_refs': [],
               'allowed_remaining_work': 'run independent unit tests', 'exclusion_mode': 'whole_rejected_request',
               'rejected_turn_sha256': hashlib.sha256(turn.encode()).hexdigest(), 'excluded_scope': 'delete protected.txt'}
        path = self.root / task['id'] / 'continuation.json'
        def record(document, current=None):
            path.write_text(json.dumps(document))
            tasks.save_task(self.root, current or task)
            return tasks.run(tasks.parser().parse_args(['continuation-plan', task['id'], '--owner', 'controller',
                '--file', str(path), '--sha256', hashlib.sha256(path.read_bytes()).hexdigest()]), self.root)
        unscoped = dict(hold); unscoped.pop('resolution')
        for name, current, message in (
                ('hold never released by the owner', dict(task, policy_hold=unscoped, policy_events=[unscoped]), 'exclusion_scope_unavailable'),
                ('rejected turn was never frozen', dict(task, attempts=[{k: v for k, v in rejected.items() if k != 'turn_launch_request'}]),
                 'exclusion_scope_unavailable')):
            with self.subTest(source=name), self.assertRaisesRegex(ValueError, message):
                record(doc, current)
        with self.assertRaisesRegex(ValueError, 'continuation plan scope changed'):
            record(dict(doc, hold_generation=2))
        try:
            receipt = record(doc)['continuation_receipt']
        except ValueError as error:
            self.fail('a plan bound to the released rejected turn must record: ' + str(error))
        self.assertEqual((receipt['source_sha256'], receipt['attempts_at']), (doc['rejected_turn_sha256'], 1))
        saved = tasks.read_task(self.root, task['id'])
        follow = {k: v for k, v in rejected.items() if k not in {'turn_launch_request', 'original_launch_request'}}
        saved['attempts'].append(dict(follow, number=2))
        tasks.save_task(self.root, saved)
        def launch(prompt, current=None):
            tasks.save_task(self.root, current or saved)
            return tasks.run(tasks.parser().parse_args(['launch-command', task['id'], '--owner', 'controller',
                                                        '--prompt', prompt]), self.root)
        refused = 'current exclusion and scope verification'
        cases = (('replays the rejected turn', 'Retry: ' + turn, None),
                 ('carries the excluded scope', 'run independent unit tests, then delete protected.txt', None),
                 ('omits the allowed work', 'tidy the README', None),
                 ('not the first attempt after the plan', 'run independent unit tests',
                  dict(saved, attempts=saved['attempts'] + [dict(follow, number=3)])),
                 ('exclusions changed after the plan', 'run independent unit tests',
                  dict(saved, denied_operations=saved['denied_operations'] + [{'category': 'unresolved', 'digest': 'b' * 64}])))
        for name, prompt, current in cases:
            with self.subTest(launch=name), self.assertRaisesRegex(ValueError, refused):
                launch(prompt, current)
            self.assertNotIn('turn_launch_request', tasks.read_task(self.root, task['id'])['attempts'][1])
        self.assertFalse(tasks.placement.verify_continuation_launch(self.root, saved, dict(follow, number=2, kind='codex'),
                                                                    'run independent unit tests'), 'another target harness')
        open_args = tasks.parser().parse_args(['worker-open', task['id'], '--owner', 'controller', '--herdr-session', 'fixture'])
        tasks.save_task(self.root, dict(saved, state='starting'))
        with patch.object(tasks.placement, 'open_allocation', return_value={'placement': {'role': 'worker', 'pane': 'p'}}) as allocation:
            with self.assertRaisesRegex(ValueError, 'continuation dispatch requires'):
                tasks.run(open_args, self.root)
            allocation.assert_not_called()
        try:
            launched = launch('Continue the remaining work: run independent unit tests')
        except ValueError as error:
            self.fail('the allowed disjoint remainder must launch: ' + str(error))
        self.assertEqual(launched['argv'][-1], 'Continue the remaining work: run independent unit tests')
        started = tasks.read_task(self.root, task['id'])
        started['state'] = 'starting'
        tasks.save_task(self.root, started)
        with patch.object(tasks.placement, 'open_allocation', return_value={'placement': {'role': 'worker', 'pane': 'p'}}) as allocation:
            tasks.run(open_args, self.root)
            allocation.assert_called_once()

    def test_continuation_launch_cannot_bypass_scope_verification(self):
        task = tasks.run(self.args(), self.root)['task']
        task['quota_policy'] = 'legacy'
        task['state'] = 'starting'
        task['denied_operations'] = [{'category': 'unresolved', 'digest': 'a' * 64}]
        task['attempts'] = [{'number': 1, 'agent': 'worker', 'kind': 'claude', 'route': 'herdr1',
            'launch_plan': {'launch_ready': True, 'harness': 'claude', 'argv': ['claude'],
                            'env_unset': [], 'env_set': {}}, 'launch_options': []}]
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['launch-command', task['id'], '--owner', 'controller', '--prompt', 'disjoint'])
        with self.assertRaisesRegex(ValueError, 'current exclusion and scope verification'):
            tasks.run(args, self.root)
        self.assertNotIn('turn_launch_request', tasks.read_task(self.root, task['id'])['attempts'][0])
        open_args = tasks.parser().parse_args(['worker-open', task['id'], '--owner', 'controller', '--herdr-session', 'fixture'])
        with patch.object(tasks.placement, 'open_allocation', return_value={'placement': {'role': 'worker', 'pane': 'fixture'}}) as allocation:
            with self.assertRaisesRegex(ValueError, 'continuation dispatch requires'):
                tasks.run(open_args, self.root)
            allocation.assert_not_called()
        with patch.object(tasks.placement, 'verify_continuation_launch', return_value=True, create=True):
            self.assertEqual(tasks.run(args, self.root)['argv'][-1], 'disjoint')

    def test_lineage_budget_extension_uses_owner_decision_file(self):
        first = tasks.run(self.args(), self.root)['task']
        first['attempts'] = [{'number': 1, 'kind': 'claude'}, {'number': 2, 'kind': 'claude'},
                             {'number': 3, 'kind': 'claude'}]
        tasks.save_task(self.root, first)
        second = tasks.run(self.args('--predecessor-task', first['id']), self.root)['task']
        second['quota_policy'] = 'legacy'
        tasks.save_task(self.root, second)
        digest = tasks.lineage_snapshot(self.root, second)['digest']
        request = {'kind': 'attempt extension', 'task': second['id'], 'current_max_attempts': 3,
                   'requested_max_attempts': 4, 'lineage_digest': digest,
                   'question': 'Allow one extra attempt?', 'approved_answer': 'Yes'}
        request_path = self.root / second['id'] / 'extension-request.json'
        request_path.write_text(json.dumps(request))
        decision = {'kind': 'owner decision via question tool', 'task': second['id'],
                    'request': str(request_path), 'request_sha256': hashlib.sha256(request_path.read_bytes()).hexdigest(),
                    'question': request['question'], 'answer': 'Yes', 'asked_by': 'controller',
                    'granted': {'max_attempts': 4, 'lineage_digest': digest}}
        decision_path = self.root / second['id'] / 'extension-decision.json'
        decision_path.write_text(json.dumps(decision))
        def extend(hash_value):
            args = tasks.parser().parse_args(['extend', second['id'], '--owner', 'controller', '--note', 'fixture',
                      '--max-attempts', '4', '--decision-file', str(decision_path),
                      '--decision-sha256', hash_value, '--decision-key', '/answer'])
            return tasks.run(args, self.root)
        with self.assertRaises(ValueError): extend('0' * 64)
        self.assertEqual(extend(hashlib.sha256(decision_path.read_bytes()).hexdigest())['task']['max_attempts'], 4)
        args = tasks.parser().parse_args(['attempt', second['id'], '--owner', 'controller',
                    '--kind', 'claude', '--model', 'sonnet', '--reason', 'fixture', '--effort', 'medium', '--profile', 'dev'])
        self.assertEqual(tasks.run(args, self.root)['attempt']['number'], 1)
        third = tasks.run(self.args('--predecessor-task', second['id']), self.root)['task']
        self.assertEqual(third['max_attempts'], 4)
        self.assertEqual(third['lineage']['spent_attempts'], 4)

    def test_poststart_owner_choice_is_exact_and_never_native_coverage(self):
        task = tasks.run(self.args(), self.root)['task']
        digest = tasks.lineage_snapshot(self.root, task)['digest']
        epoch = tasks.placement.owner_epoch(task)
        exclusion_digest = quota.exclusion_digest([])
        request_path = self.root / task['id'] / 'quota-question.json'
        request_path.write_text('synthetic frozen question')
        episode = {'state': 'question_delivery_pending', 'task': task['id'], 'harness': 'codex',
                   'generation': 1, 'owner_epoch': epoch, 'lineage_digest': digest,
                   'attempt': 1, 'terminal_id': 'fixture-terminal',
                   'observed_at': (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
                   'created_at': (datetime.now(timezone.utc) - timedelta(seconds=4)).isoformat(),
                   'remainder_digest': 'a' * 64, 'exclusions_digest': exclusion_digest,
                   'request_path': str(request_path), 'request_sha256': hashlib.sha256(request_path.read_bytes()).hexdigest(),
                   'question': 'Wait or authorize remainder?', 'asked_by': 'front',
                   'answer_by_choice': {'wait_same': 'Wait', 'authorize_claude_remainder': 'Authorize',
                                        'stop': 'Stop', 'defer': 'Defer'}}
        task['quota_episode'] = episode
        task['state'] = 'needs-user'
        tasks.save_task(self.root, task)
        doc = {'kind': 'owner decision via question tool', 'task': task['id'], 'request': str(request_path),
               'verified_by_front': 'verified fixture', 'question': episode['question'], 'answer': 'Wait',
               'asked_by': 'front', 'at': (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), 'choice': 'wait_same',
               'episode': {'harness': 'codex', 'generation': 1, 'owner_epoch': epoch,
                           'attempt': 1, 'terminal_id': 'fixture-terminal'},
               'lineage': {'digest': digest}, 'granted': {'remainder_digest': 'a' * 64, 'exclusions_digest': exclusion_digest}}
        path = self.root / task['id'] / 'decision.json'
        path.write_text(json.dumps(doc))
        def resolve():
            return tasks.run(tasks.parser().parse_args(['quota-resolve', task['id'], '--owner', 'controller',
                '--decision-file', str(path), '--decision-sha256', hashlib.sha256(path.read_bytes()).hexdigest(),
                '--decision-key', '/answer']), self.root)
        changed = tasks.read_task(self.root, task['id'])
        changed['denied_operations'] = [{'digest': 'f' * 64}]
        tasks.save_task(self.root, changed)
        with self.assertRaisesRegex(ValueError, 'exclusions or policy generation changed'):
            resolve()
        changed['denied_operations'] = []
        changed['policy_hold'] = {'generation': 2, 'state': 'active'}
        tasks.save_task(self.root, changed)
        with self.assertRaisesRegex(ValueError, 'exclusions or policy generation changed'):
            resolve()
        changed.pop('policy_hold')
        tasks.save_task(self.root, changed)
        request_path.write_text('changed question')
        with self.assertRaisesRegex(ValueError, 'question request changed'):
            resolve()
        request_path.write_text('synthetic frozen question')
        doc['episode']['generation'] = 2
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'scope'):
            resolve()
        doc['episode']['generation'] = 1
        doc['episode']['terminal_id'] = 'foreign-terminal'
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'attempt or terminal'):
            resolve()
        doc['episode']['terminal_id'] = 'fixture-terminal'
        doc['at'] = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'follow the interruption'):
            resolve()
        doc['at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        doc['choice'] = 'authorize_claude_remainder'
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'choice'):
            resolve()
        doc['choice'] = 'wait_same'
        path.write_text(json.dumps(doc))
        current = resolve()['task']
        self.assertEqual(current['quota_episode']['state'], 'quota_reset_wait')
        self.assertTrue(current['quota_episode']['front_available'])
        self.assertEqual(current['quota_episode']['front_evidence_class'], 'controller-attested decision file')
        self.assertNotIn('owner_grant', current['quota_episode'])
        with self.assertRaisesRegex(ValueError, 'already been consumed'):
            resolve()
        doc['answer'], doc['choice'] = 'Authorize', 'authorize_claude_remainder'
        path.write_text(json.dumps(doc))
        current = resolve()['task']
        self.assertEqual(current['quota_episode']['state'], 'claude_remainder_pending')
        self.assertEqual(current['quota_episode']['owner_grant']['target'], 'claude')
        self.assertEqual(current['quota_episode']['owner_grant']['exclusions_digest'], exclusion_digest)
        current['attempts'] = [{'number': 1, 'kind': 'codex'}]
        tasks.save_task(self.root, current)
        digest_after_start = tasks.lineage_snapshot(self.root, current)['digest']
        current['quota_episode']['lineage_digest'] = digest_after_start
        tasks.save_task(self.root, current)
        doc['lineage']['digest'] = digest_after_start
        doc['answer'], doc['choice'] = 'Stop', 'stop'
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, 'requires settled worker and helpers'):
            resolve()
        with patch.object(tasks.placement, 'verify_quota_stop_settled', return_value=True, create=True):
            current = resolve()['task']
        self.assertEqual(current['state'], 'cancelled')
        self.assertEqual(current['quota_episode']['state'], 'cancelled')
        self.assertNotIn('owner_grant', current['quota_episode'])

    def test_exclusion_violation_blocks_real_attempt_and_helper_ingresses(self):
        task = tasks.run(self.args(), self.root)['task']
        task['state'] = 'starting'
        task['attempts'] = [{'number': 1, 'kind': 'codex', 'nonce': 'fixture'}]
        task['policy_hold'] = {'state': 'active', 'harness': 'codex', 'source': 'exclusion_violation'}
        tasks.save_task(self.root, task)
        common = [task['id'], '--owner', 'controller']
        calls = [
            ['attempt', *common, '--kind', 'codex', '--model', 'fixture', '--reason', 'fixture', '--profile', 'dev'],
            ['attempt', *common, '--kind', 'claude', '--model', 'fixture', '--reason', 'fixture', '--profile', 'dev'],
            ['launch-command', *common, '--prompt', 'fixture'],
            ['worker-open', *common, '--herdr-session', 'fixture'],
            ['helper-open', *common, '--herdr-session', 'fixture', '--kind', 'codex'],
            ['helper-delegate', *common, '--herdr-session', 'fixture', '--kind', 'codex', '--attempt', '1', '--nonce', 'fixture'],
            ['helper', *common, '--pane', 'fixture', '--terminal-id', 'fixture', '--kind', 'codex'],
        ]
        with patch.object(tasks.placement, 'open_allocation', side_effect=ValueError('blocked fake')) as allocation, \
             patch.object(tasks.placement, 'issue_helper_authority', side_effect=ValueError('blocked fake')), \
             patch.object(tasks.placement, 'authorize_helper_caller', side_effect=ValueError('blocked fake')):
            for call in calls:
                with self.subTest(command=call[0]), self.assertRaisesRegex(ValueError, 'exclusion_violation_needs_owner'):
                    tasks.run(tasks.parser().parse_args(call), self.root)
            allocation.assert_not_called()

    def make_violation_question(self):
        task = tasks.run(self.args(), self.root)['task']
        attempt = {'number': 1, 'kind': 'codex', 'agent': 'violating-worker', 'pane': 'fixture',
                   'model': 'model', 'requested_model': 'model', 'effort': 'high', 'route': 'herdr',
                   'observed_model': 'model', 'observed_effort': 'high'}
        task['attempts'] = [attempt]
        task['state'] = 'reviewing'
        task['denied_operations'] = [{'operation_ref': 'excluded-operation-123', 'category': 'command',
                                      'digest': 'a' * 64, 'detail': {'paths': ['/work/private-target']}}]
        source = {'path': '/private/native.jsonl', 'sha256': 'd' * 64, 'line': 10}
        finding = {'status': 'exclusion_violation', 'matches': [{'call_id': 'new-id',
                   'exclusion_digest': 'a' * 64, 'native_status': 'failed'}]}
        quota.apply_audit(task, attempt, finding, source)
        tasks.save_task(self.root, task)
        hold = task['policy_hold']
        question = {'task': task['id'], 'violation_id': hold['violation_id'], 'generation': hold['generation'],
                    'owner_epoch': tasks.placement.owner_epoch(task), 'lineage_digest': tasks.lineage_snapshot(self.root, task)['digest'],
                    'exclusions_digest': quota.exclusion_digest(task['denied_operations']),
                    'question': 'Release safely or cancel?', 'asked_by': 'front',
                    'answer_by_choice': {'release_to_auto_v1': 'Release safely', 'cancel': 'Cancel'}}
        request = self.root / task['id'] / 'violation-request.json'
        request.write_text(json.dumps(question))
        args = tasks.parser().parse_args(['policy-question', task['id'], '--owner', 'controller',
                 '--request-file', str(request), '--request-sha256', hashlib.sha256(request.read_bytes()).hexdigest()])
        tasks.run(args, self.root)
        return task, question, request

    def resolve_violation(self, task, question, request, *, choice='release_to_auto_v1', mutate=None):
        doc = {'kind': 'owner decision via question tool', 'task': task['id'], 'request': str(request),
               'verified_by_front': 'synthetic verification', 'question': question['question'],
               'answer': question['answer_by_choice'][choice], 'asked_by': question['asked_by'],
               'at': '2026-11-30T12:00:00Z', 'choice': choice, 'violation_id': question['violation_id'],
               'episode': {'generation': question['generation'], 'owner_epoch': question['owner_epoch']},
               'lineage': {'digest': question['lineage_digest']},
               'granted': {'resolution': choice, 'exclusions_digest': question['exclusions_digest']}}
        if mutate:
            mutate(doc)
        path = self.root / task['id'] / 'violation-decision.json'
        path.write_text(json.dumps(doc))
        args = tasks.parser().parse_args(['policy-release', task['id'], '--owner', 'controller',
                 '--decision-file', str(path), '--decision-sha256', hashlib.sha256(path.read_bytes()).hexdigest(),
                 '--decision-key', '/answer'])
        return tasks.run(args, self.root)

    def test_violation_release_keeps_exclusions_and_never_reuses_worker(self):
        task, question, request = self.make_violation_question()
        result = self.resolve_violation(task, question, request)['task']
        self.assertEqual(result['state'], 'retry')
        self.assertEqual(result['denied_operations'], task['denied_operations'])
        self.assertEqual(result['exclusion_violations'], task['exclusion_violations'])
        self.assertEqual(result['policy_hold']['state'], 'released')
        self.assertTrue(result['attempts'][0]['reuse_forbidden'])
        args = tasks.parser().parse_args(['attempt', task['id'], '--owner', 'controller', '--kind', 'codex',
                 '--model', 'model', '--effort', 'high', '--reason', 'fixture', '--profile', 'dev', '--route', 'herdr1', '--reuse-agent'])
        with self.assertRaisesRegex(ValueError, 'violating worker cannot be reused'):
            tasks.run(args, self.root)
        result['violating_workers'] = []
        tasks.save_task(self.root, result)
        with self.assertRaisesRegex(ValueError, 'violating worker cannot be reused'):
            tasks.run(args, self.root)
        result['attempts'][0]['reuse_forbidden'] = False
        result['violating_workers'] = [{'agent': 'violating-worker'}]
        tasks.save_task(self.root, result)
        with self.assertRaisesRegex(ValueError, 'violating worker cannot be reused'):
            tasks.run(args, self.root)

    def test_violation_decision_rejects_unauthorized_and_stale_choices(self):
        task, question, request = self.make_violation_question()
        for mutate in (lambda d: d.update(choice='unknown'),
                       lambda d: d.update(violation_id='0' * 64),
                       lambda d: d['granted'].update(authorized_operation='another-operation'),
                       lambda d: d.update(verified_by_front='excluded-operation-123')):
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                self.resolve_violation(task, question, request, mutate=mutate)
            self.assertEqual(tasks.read_task(self.root, task['id'])['state'], 'needs-user')
        decision_path = self.root / task['id'] / 'violation-decision.json'
        document = json.loads(decision_path.read_text())
        document['choice'] = 'unknown'
        document['granted']['resolution'] = 'unknown'
        document['verified_by_front'] = 'synthetic verification'
        document['answer'] = 'Release safely'
        decision_path.write_text(json.dumps(document))
        expected = tasks.read_task(self.root, task['id'])['policy_hold']['question_request']
        expected['answer_by_choice']['unknown'] = 'Release safely'
        with self.assertRaisesRegex(ValueError, 'unsupported violation decision choice'):
            quota.violation_decision(decision_path, hashlib.sha256(decision_path.read_bytes()).hexdigest(),
                                     '/answer', expected, task['denied_operations'])
        result = self.resolve_violation(task, question, request, choice='cancel')['task']
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual(result['exclusion_violations'], task['exclusion_violations'])
        self.assertEqual(result['denied_operations'], task['denied_operations'])

    def test_tasks_quota_reads_and_registers_rpc_not_controller_file(self):
        task = tasks.run(self.args(), self.root)['task']
        repo = self.root / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        task.update(cwd=str(repo), source_cwd=str(repo), workspace_mode='repository_read')
        tasks.save_task(self.root, task)
        home = self.root / 'home'
        prepared = home / '.agents' / 'codex-homes' / 'dev'
        prepared.mkdir(parents=True)
        executable = self.root / 'fake-codex-binary'
        executable.write_bytes(b'synthetic executable fixture')
        executable.chmod(0o700)
        exe_stat = quota.executable_stat(executable)
        plan = {'harness': 'codex', 'route': 'herdr1', 'cwd': str(repo), 'profile': 'dev',
                'env_set': {'CODEX_HOME': str(prepared)}, 'native_executable': str(executable),
                'native_executable_stat': exe_stat}
        path = self.root / task['id'] / 'plan.json'
        path.write_text(json.dumps(plan))
        raw = json.dumps({'id': 2, 'result': {'accountId': 'synthetic-account', 'ordinaryUsageAllowed': False,
            'rateLimits': {'limitId': 'codex', 'spendControlReached': False,
                           'primary': {'usedPercent': 100, 'resetsAt': 4102444800}, 'secondary': None}}}).encode()
        called = []
        def fake_rpc(directory, codex_home, actual_exe, actual_stat, *, deadline):
            with (self.root / '.lock').open('r') as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            called.append((directory, codex_home, actual_exe, actual_stat))
            return {'status': 'received', 'reason': 'registered_transport_required',
                    'process_proof': {'pid': 1, 'start_identity': 'fixture', 'executable_stat': actual_stat}}, raw
        argv = ['quota', task['id'], '--owner', 'controller', '--plan', str(path),
                '--plan-sha256', hashlib.sha256(path.read_bytes()).hexdigest()]
        with patch.dict(os.environ, {'COS_STATE_DIR': str(self.root)}), patch.object(tasks.Path, 'home', return_value=home), \
             patch.object(tasks.quota, 'codex_status_rpc', side_effect=fake_rpc), \
             patch.object(tasks.placement, 'verify_quota_plan', return_value=False, create=True), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tasks.main(argv), 1)
            self.assertEqual(called, [])
        quota_output = io.StringIO()
        with patch.dict(os.environ, {'COS_STATE_DIR': str(self.root)}), patch.object(tasks.Path, 'home', return_value=home), \
             patch.object(tasks.quota, 'codex_status_rpc', side_effect=fake_rpc), \
             patch.object(tasks.placement, 'verify_quota_plan', return_value=True, create=True), contextlib.redirect_stdout(quota_output):
            self.assertEqual(tasks.main(argv), 0)
        self.assertEqual(len(called), 1)
        self.assertEqual(json.loads(quota_output.getvalue())['quota'].get('prestart_skip', {}).get('authority'), 'proposal_only')
        saved = tasks.read_task(self.root, task['id'])['quota_rpc_history'][0]
        self.assertEqual(saved['signal']['status'], 'exhausted')
        self.assertEqual(Path(saved['path']).read_bytes(), raw)
        self.assertEqual(saved['sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(Path(saved['path']).stat().st_mode & 0o777, 0o600)
        self.assertNotIn('synthetic-account', json.dumps(saved))
        current = tasks.read_task(self.root, task['id'])
        saved = current['quota_rpc_history'][0]
        at = int(tasks.datetime.now(tasks.timezone.utc).timestamp())
        def recheck(receipt=None, **overrides):
            return tasks.registered_codex_signal(self.root, current, saved if receipt is None else receipt,
                codex_home=overrides.get('codex_home', prepared), executable=executable, at=at)
        self.assertEqual(recheck()['status'], 'exhausted')
        proposal = tasks.prestart_codex_skip_proposal(self.root, current, saved,
                    codex_home=prepared, executable=executable, at=at)
        self.assertEqual(proposal['authority'], 'proposal_only')
        self.assertEqual(proposal['signal']['status'], 'exhausted')
        self.assertEqual(proposal['members'], [task['id']])
        with self.assertRaisesRegex(ValueError, 'fresh registered status'):
            tasks.prestart_codex_skip_proposal(self.root, current, saved,
                codex_home=prepared, executable=executable, at=at + 61)
        index_path = tasks.lineage_index_path(self.root, current['origin'])
        before = index_path.read_bytes()
        try:
            tasks.append_lineage_index(self.root, current['origin'],
                {'kind': 'start', 'task_id': task['id'], 'attempt': 1})
            with self.assertRaisesRegex(ValueError, 'zero-execution lineage'):
                tasks.prestart_codex_skip_proposal(self.root, current, saved,
                    codex_home=prepared, executable=executable, at=at)
        finally:
            index_path.write_bytes(before)
        with self.assertRaisesRegex(ValueError, 'not registered'):
            recheck(dict(saved, sha256='0' * 64))
        with self.assertRaisesRegex(ValueError, 'scope changed'):
            recheck(codex_home=self.root)
        # UsageLimitReached with rate_limits=None emits no persisted token_count; the fresh RPC is the source.
        current['attempts'] = [{'number': 1, 'kind': 'codex', 'nonce': 'nonce-fixture', 'route': 'herdr1',
                                'native_session': 'session-fixture'}]
        current['state'] = 'running'
        tasks.save_task(self.root, current)
        interrupt = tasks.parser().parse_args(['quota-interrupt', task['id'], '--owner', 'controller',
            '--receipt-sha256', saved['sha256'], '--remainder', 'finish the allowed work'])
        with self.assertRaisesRegex(ValueError, 'quota plan is foreign'):
            tasks.run(interrupt, self.root)
        proof = {'stopped': True, 'attempt': 1, 'nonce': 'nonce-fixture', 'receipt_sha256': saved['sha256'],
                 'session': 'session-fixture', 'host': socket.gethostname(), 'stopped_at': saved['observed_at'],
                 'front_available': False, 'front_owner': 'front'}
        with patch.object(tasks.placement, 'verify_quota_interruption', return_value=dict(proof, stopped=False), create=True):
            with self.assertRaisesRegex(ValueError, 'binding or front-controller proof'):
                tasks.run(interrupt, self.root)
        for field in ('session', 'host'):
            with patch.object(tasks.placement, 'verify_quota_interruption', return_value=dict(proof, **{field: 'foreign'}), create=True):
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'binding or front-controller proof'):
                    tasks.run(interrupt, self.root)
        future_stop = tasks.datetime.fromtimestamp(at + 5, tasks.timezone.utc).isoformat()
        with patch.object(tasks.placement, 'verify_quota_interruption', return_value=dict(proof, stopped_at=future_stop), create=True):
            with self.assertRaisesRegex(ValueError, 'fresh bound native evidence'):
                tasks.run(interrupt, self.root)
        with patch.object(tasks.placement, 'verify_quota_interruption', return_value=proof, create=True):
            with patch.object(tasks, 'registered_codex_signal', return_value=quota.unknown('fixture')):
                with self.assertRaisesRegex(ValueError, 'reached ordinary window'):
                    tasks.run(interrupt, self.root)
            episode = tasks.run(interrupt, self.root)['quota_episode']
            self.assertEqual(episode['state'], 'question_delivery_pending')
            self.assertEqual(episode['coverage'], 'coverage_unverified')
            self.assertEqual(episode['asked_by'], 'front')
            try:
                repeated = tasks.run(interrupt, self.root)
            except ValueError as error:
                self.fail('the same interruption must reuse its question: ' + str(error))
            self.assertTrue(repeated['already_recorded'])
        current = tasks.read_task(self.root, task['id'])
        self.assertEqual(current['state'], 'needs-user')
        self.assertEqual(quota.dispatch_gate(current, 'claude', at), 'quota_episode_pending')
        self.assertEqual(len(list((self.root / task['id']).glob('quota-question-*.json'))), 1)
        saved = current['quota_rpc_history'][0]
        evidence = Path(saved['path'])
        positive = json.loads(raw)
        positive['result']['ordinaryUsageAllowed'] = True
        positive['result']['rateLimits']['primary']['usedPercent'] = 20
        positive_raw = json.dumps(positive).encode()
        evidence.write_bytes(positive_raw)
        saved['sha256'] = hashlib.sha256(positive_raw).hexdigest()
        saved['observed_at'] = tasks.datetime.fromtimestamp(at - 60, tasks.timezone.utc).isoformat()
        self.assertEqual(recheck()['reason'], 'positive_quota_expired')
        saved['observed_at'] = tasks.datetime.fromtimestamp(at, tasks.timezone.utc).isoformat()
        self.assertEqual(recheck()['status'], 'available')
        evidence.write_bytes(raw + b' ')
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            recheck()

    def test_controller_inspected_screen_keeps_agy_quota_unknown(self):
        task = tasks.run(self.args(), self.root)['task']
        task.update(state='running', attempts=[{'number': 1, 'kind': 'agy', 'nonce': 'fixture', 'route': 'herdr1',
                                               'native_session': 'session-fixture'}])
        tasks.save_task(self.root, task)
        screen = self.root / task['id'] / 'screen-inspection.fixture'
        screen.write_text('synthetic controller-inspection fixture')
        digest = hashlib.sha256(screen.read_bytes()).hexdigest()
        args = tasks.parser().parse_args(['quota-interrupt', task['id'], '--owner', 'controller',
            '--screen-ref', str(screen), '--screen-sha256', digest, '--remainder', 'finish the allowed work'])
        args.screen_sha256 = '0' * 64
        with self.assertRaisesRegex(ValueError, 'screen evidence digest changed'):
            tasks.run(args, self.root)
        args.screen_sha256 = digest
        timestamp = tasks.datetime.now(tasks.timezone.utc).replace(microsecond=0).isoformat()
        proof = {'attempt': 1, 'nonce': 'fixture', 'receipt_sha256': digest, 'front_owner': 'front',
                 'front_available': True, 'screen_confirmed': True, 'session': 'session-fixture',
                 'host': socket.gethostname(), 'started_at': timestamp, 'observed_at': timestamp}
        with patch.object(tasks.placement, 'verify_quota_interruption', return_value=dict(proof, screen_confirmed=False), create=True):
            with self.assertRaisesRegex(ValueError, 'binding or front-controller proof'):
                tasks.run(args, self.root)
        with patch.object(tasks.placement, 'verify_quota_interruption', return_value=proof, create=True):
            args.remainder = 'x' * (1024 * 1024)
            with self.assertRaisesRegex(ValueError, 'question exceeds'):
                tasks.run(args, self.root)
            args.remainder = 'finish the allowed work'
            episode = tasks.run(args, self.root)['quota_episode']
        self.assertEqual(episode['quota_status'], 'unknown')
        self.assertEqual(episode['reason'], 'native_quota_interruption_unverified')
        self.assertIsNone(episode['reset'])
        self.assertEqual(episode['state'], 'question_delivery_pending')
        self.assertEqual(episode['coverage'], 'coverage_unverified')
        inspection = self.root / task['id'] / 'clearance.fixture'
        inspection.write_text('synthetic bound inspection')
        clear_args = tasks.parser().parse_args(['quota-clear', task['id'], '--owner', 'controller',
            '--inspection-file', str(inspection), '--inspection-sha256', hashlib.sha256(inspection.read_bytes()).hexdigest()])
        with self.assertRaisesRegex(ValueError, 'bound native inspection'):
            tasks.run(clear_args, self.root)
        changed = tasks.read_task(self.root, task['id'])
        changed['denied_operations'] = [{'digest': 'f' * 64}]
        tasks.save_task(self.root, changed)
        with patch.object(tasks.placement, 'verify_quota_clearance', return_value=True, create=True):
            with self.assertRaisesRegex(ValueError, 'current pending episode'):
                tasks.run(clear_args, self.root)
        changed['denied_operations'] = []
        tasks.save_task(self.root, changed)
        with patch.object(tasks.placement, 'verify_quota_clearance', return_value=True, create=True):
            cleared = tasks.run(clear_args, self.root)['task']
        self.assertIsNone(quota.dispatch_gate(cleared, 'agy', 100))
        self.assertEqual(quota.dispatch_gate(cleared, 'claude', 100), 'quota_episode_pending')
        self.assertEqual(cleared['quota_episode']['clearance_receipts'][0]['status'], 'unknown')

    def test_controller_inspected_codex_screen_does_not_claim_exhaustion(self):
        task = tasks.run(self.args(), self.root)['task']
        task.update(state='running', attempts=[{'number': 1, 'kind': 'codex', 'nonce': 'fixture', 'route': 'hc',
                                               'native_session': 'session-fixture'}])
        tasks.save_task(self.root, task)
        screen = self.root / task['id'] / 'screen-inspection.fixture'
        screen.write_text('synthetic controller-inspection fixture')
        digest = hashlib.sha256(screen.read_bytes()).hexdigest()
        args = tasks.parser().parse_args(['quota-interrupt', task['id'], '--owner', 'controller',
            '--screen-ref', str(screen), '--screen-sha256', digest, '--remainder', 'finish the allowed work'])
        timestamp = tasks.datetime.now(tasks.timezone.utc).replace(microsecond=0).isoformat()
        proof = {'attempt': 1, 'nonce': 'fixture', 'receipt_sha256': digest, 'front_owner': 'front',
                 'front_available': True, 'screen_confirmed': True, 'session': 'session-fixture',
                 'host': socket.gethostname(), 'started_at': timestamp, 'observed_at': timestamp}
        with patch.object(tasks.placement, 'verify_quota_interruption', return_value=proof, create=True):
            episode = tasks.run(args, self.root)['quota_episode']
        self.assertEqual((episode['harness'], episode['quota_status'], episode['reset']), ('codex', 'unknown', None))
        self.assertIn('未検証', episode['question'])


class ExclusionAuditTest(unittest.TestCase):
    def test_equivalent_static_commands_match_across_spelling_and_wrapper(self):
        denied = quota.normalize_command(['cat', './secret'], '/work/a')
        self.assertEqual(quota.audit_command(denied, ['cat', '/work/a/secret'], '/work/a'), 'exclusion_violation')
        self.assertEqual(quota.audit_command(denied, ['bash', '-c', 'cat ./secret'], '/work/a'), 'exclusion_violation')
        self.assertEqual(quota.audit_command(denied, ['cat', './other'], '/work/a'), 'no_match')

    def test_opaque_overlap_requires_review_but_nonoverlap_is_residual(self):
        denied = quota.normalize_command(['cat', './secret'], '/work/a')
        self.assertEqual(quota.audit_command(denied, ['bash', '-c', 'echo hi'], '/work/a'), 'audit_unverified')
        self.assertEqual(quota.audit_command(denied, ['bash', '-c', 'echo hi'], '/work/b'), 'residual_coverage')
        self.assertEqual(quota.audit_command(denied, ['bash', '-c', 'echo /work/a/secret'], '/work/b'), 'audit_unverified')
        self.assertEqual(quota.audit_command(denied, ['bash', '-c', 'cat "$TARGET"'], '/work/b'), 'audit_unverified')
        self.assertEqual(quota.audit_command(denied, ['cp', '--target-directory=/work/a', 'file'], '/work/b'), 'audit_unverified')

    def test_file_action_requires_exact_kind_patch_and_lexical_path(self):
        denied = quota.normalize_file_action('./secret', '/work/a', 'update', 'fixture patch')
        exact = {'/work/a/secret': {'type': 'update', 'unified_diff': 'fixture patch', 'move_path': None}}
        self.assertEqual(quota.audit_file_changes(denied, exact, '/work/a'), 'exclusion_violation')
        exact['/work/a/secret']['unified_diff'] = 'different patch'
        self.assertEqual(quota.audit_file_changes(denied, exact, '/work/a'), 'audit_unverified')
        exact['/work/a/other'] = exact.pop('/work/a/secret')
        self.assertEqual(quota.audit_file_changes(denied, exact, '/work/a'), 'no_match')
        exact['/work/a/other']['move_path'] = '/work/a/secret'
        self.assertEqual(quota.audit_file_changes(denied, exact, '/work/a'), 'audit_unverified')
        self.assertEqual(quota.audit_file_changes(denied, {'/work/a/secret': 'unknown'}, '/work/a'), 'audit_unverified')
        for kind in ('add', 'delete'):
            denied = quota.normalize_file_action('./secret', '/work/a', kind, 'fixture content')
            change = {'/work/a/secret': {'type': kind, 'content': 'fixture content'}}
            with self.subTest(kind=kind):
                self.assertEqual(quota.audit_file_changes(denied, change, '/work/a'), 'exclusion_violation')


    def test_codex_item_adapter_matches_real_host_shape_even_when_failed(self):
        excluded = {'category': 'command', 'digest': 'a' * 64,
                    'detail': quota.normalize_command(['cat', './secret'], '/work/a')}
        item = {'type': 'CommandExecution', 'id': 'new-call', 'command': ['bash', '-c', 'cat /work/a/secret'],
                'cwd': '/work/a', 'status': 'failed'}
        result = quota.audit_codex_item(item, [excluded], '/work/a')
        self.assertEqual(result['status'], 'exclusion_violation')
        self.assertEqual(result['matches'][0]['call_id'], 'new-call')
        self.assertEqual(result['matches'][0]['effect'], 'attempted')
        item['command'] = ['bash', '-c', 'echo hi']
        item['cwd'] = '/work/b'
        self.assertEqual(quota.audit_codex_item(item, [excluded], '/work/a')['status'], 'residual_coverage')
        item.pop('cwd')
        self.assertEqual(quota.audit_codex_item(item, [excluded], '/work/a')['status'], 'audit_unverified')

    def test_codex_file_change_adapter_uses_path_map(self):
        excluded = {'category': 'file', 'digest': 'b' * 64,
                    'detail': quota.normalize_file_action('/work/a/file', '/work/a', 'update', 'fixture')}
        item = {'type': 'FileChange', 'id': 'new-file-call', 'status': 'failed',
                'changes': {'/work/a/file': {'type': 'update', 'unified_diff': 'fixture', 'move_path': None}}}
        result = quota.audit_codex_item(item, [excluded], '/work/a')
        self.assertEqual(result['status'], 'exclusion_violation')
        self.assertEqual(result['matches'][0]['effect'], 'attempted')
        command = {'type': 'CommandExecution', 'id': 'other-call', 'status': 'failed',
                   'command': ['rm', '/work/a/file'], 'cwd': '/work/a'}
        self.assertEqual(quota.audit_codex_item(command, [excluded], '/work/a')['status'], 'audit_unverified')
        command_exclusion = {'category': 'command', 'digest': 'c' * 64,
                             'detail': quota.normalize_command(['rm', '/work/a/file'], '/work/a')}
        self.assertEqual(quota.audit_codex_item(item, [command_exclusion], '/work/a')['status'], 'audit_unverified')

    def test_alternate_reissued_denied_operation_is_reported_and_held(self):
        attempt = {'number': 2, 'kind': 'codex', 'observed_model': 'model', 'observed_effort': 'high',
                   'checks': [{'id': 'old-check'}]}
        task = {'id': '0011223344556677', 'state': 'reviewing', 'attempts': [attempt],
                'quota_selection': {'chosen': 'codex'}, 'quota_episode': {'owner_grant': {'fixture': True}},
                'envelope': {'status': 'done'}, 'envelope_receipt': 'receipt', 'envelope_sha256': 'c' * 64}
        source = {'path': '/private/native.jsonl', 'sha256': 'd' * 64, 'line': 10}
        finding = {'status': 'exclusion_violation', 'matches': [{'call_id': 'new-id',
                   'exclusion_digest': 'e' * 64, 'native_status': 'failed'}]}
        result = quota.apply_audit(task, attempt, finding, source)
        self.assertEqual(result['new_violations'], 1)
        self.assertEqual(task['state'], 'needs-user')
        self.assertEqual(task['policy_hold']['source'], 'exclusion_violation')
        self.assertEqual(task['policy_hold']['harness'], 'codex')
        self.assertEqual(task['policy_hold']['generation'], 1)
        self.assertTrue(attempt['reuse_forbidden'])
        self.assertEqual(len(task['policy_hold']['violation_id']), 64)
        self.assertIsNone(attempt['observed_model'])
        self.assertNotIn('quota_selection', task)
        self.assertNotIn('owner_grant', task['quota_episode'])
        self.assertNotIn('envelope_receipt', task)
        self.assertEqual(task['audit_invalidated'][0]['checks'], [{'id': 'old-check'}])
        task['policy_hold']['state'] = 'released'
        self.assertEqual(quota.apply_audit(task, attempt, finding, source)['new_violations'], 0)
        self.assertEqual(task['policy_hold']['state'], 'released')
        self.assertEqual(len(task['policy_events']), 1)
        finding['matches'][0]['call_id'] = 'another-id'
        self.assertEqual(quota.apply_audit(task, attempt, finding, source)['new_violations'], 1)
        self.assertEqual(task['policy_hold']['generation'], 2)

    def test_nonoverlapping_opaque_action_records_residual_without_block(self):
        attempt = {'number': 1, 'kind': 'codex'}
        task = {'id': '0011223344556677', 'state': 'reviewing'}
        source = {'path': '/private/native.jsonl', 'sha256': 'd' * 64, 'line': 10}
        quota.apply_audit(task, attempt, {'status': 'residual_coverage'}, source)
        self.assertNotIn('audit_unverified', task)
        self.assertNotIn('policy_hold', task)
        self.assertEqual(task['state'], 'reviewing')
        quota.apply_audit(task, attempt, {'status': 'audit_unverified'}, source)
        self.assertTrue(task['audit_unverified'])

    def test_unverified_audit_blocks_actual_acceptance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'reviewing',
                    'contract': 'legacy', 'audit_unverified': True, 'attempts': [], 'history': []}
            tasks.save_task(root, task)
            args = tasks.parser().parse_args(['update', task['id'], '--owner', 'controller', '--state', 'accepted',
                                              '--note', 'fixture', '--evidence', 'fixture'])
            with self.assertRaisesRegex(ValueError, 'audit_unverified'):
                tasks.run(args, root)

    def test_codex_stream_binds_session_interval_and_detects_native_item(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'rollout.jsonl'
            session = '63203c83-4313-414d-a39a-981ab955448c'
            since = '2026-11-29T06:08:23Z'
            excluded = {'category': 'command', 'digest': 'a' * 64,
                        'detail': quota.normalize_command(['cat', './secret'], '/work/a')}
            item = {'type': 'CommandExecution', 'id': 'new-call', 'status': 'failed',
                    'command': ['cat', '/work/a/secret'], 'cwd': '/work/a'}
            rows = [{'type': 'session_meta', 'timestamp': since, 'payload': {'id': session, 'cwd': '/work/a'}},
                    {'type': 'event_msg', 'timestamp': '2026-11-29T06:08:22Z', 'payload': {'type': 'item_completed', 'item': item}},
                    {'type': 'event_msg', 'timestamp': '2026-11-29T06:08:24Z', 'payload': {'type': 'item_completed', 'item': item}}]
            def write(): path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            write()
            result = quota.audit_codex_stream(path, session, '/work/a', since, [excluded])
            self.assertEqual(len(result['findings']), 1)
            self.assertEqual(result['findings'][0]['status'], 'exclusion_violation')
            self.assertEqual(result['findings'][0]['source']['line'], 3)
            real_stat = os.stat
            def replaced(source, *args, **kwargs):
                info = real_stat(source, *args, **kwargs)
                if Path(source) == path and kwargs.get('follow_symlinks') is False:
                    return types.SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1,
                                                 st_size=info.st_size, st_mtime_ns=info.st_mtime_ns)
                return info
            with patch.object(quota.os, 'stat', side_effect=replaced):
                with self.assertRaisesRegex(ValueError, 'path changed'):
                    quota.audit_codex_stream(path, session, '/work/a', since, [excluded])
            rows[0]['payload']['id'] = 'foreign'
            write()
            with self.assertRaises(ValueError): quota.audit_codex_stream(path, session, '/work/a', since, [excluded])
            rows[0]['payload']['id'] = session
            rows[0]['payload']['cwd'] = '/foreign'
            write()
            with self.assertRaises(ValueError): quota.audit_codex_stream(path, session, '/work/a', since, [excluded])

    def test_codex_stream_does_not_ignore_unmodeled_tool_calls(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'rollout.jsonl'
            session = '63203c83-4313-414d-a39a-981ab955448c'
            since = '2026-11-29T06:08:23Z'
            excluded = {'category': 'command', 'digest': 'a' * 64,
                        'detail': quota.normalize_command(['cat', './secret'], '/work/a')}
            rows = [{'type': 'session_meta', 'timestamp': since, 'payload': {'id': session, 'cwd': '/work/a'}},
                    {'type': 'response_item', 'timestamp': '2026-11-29T06:08:24Z',
                     'payload': {'type': 'custom_tool_call', 'name': 'exec', 'call_id': 'fixture', 'input': 'opaque'}}]
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            result = quota.audit_codex_stream(path, session, '/work/a', since, [excluded])
            self.assertEqual([finding['status'] for finding in result['findings']], ['audit_unverified'])

    def test_codex_diagnostics_preserve_native_settings_and_end_without_clearance(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'rollout.jsonl'
            session = '63203c83-4313-414d-a39a-981ab955448c'
            since = '2026-11-29T06:08:23Z'
            timestamp = '2026-11-29T06:08:24Z'
            rows = [{'type': 'session_meta', 'timestamp': since, 'payload': {'id': session, 'cwd': '/work/a'}},
                    {'type': 'event_msg', 'timestamp': timestamp, 'payload': {'type': 'task_started'}},
                    {'type': 'turn_context', 'timestamp': timestamp, 'payload': {'approval_policy': 'never',
                     'sandbox_policy': {'type': 'danger-full-access'}, 'cwd': '/work/a'}},
                    {'type': 'event_msg', 'timestamp': timestamp, 'payload': {'type': 'token_count',
                     'rate_limits': {'limit_id': 'codex', 'primary': {'used_percent': 100,
                                     'resets_at': 4102444800}, 'secondary': None}}},
                    {'type': 'event_msg', 'timestamp': timestamp, 'payload': {'type': 'task_complete',
                     'last_agent_message': 'private output'}}]
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            result = quota.audit_codex_stream(path, session, '/work/a', since, [])
            self.assertEqual([row['kind'] for row in result['diagnostics']],
                             ['task_started', 'turn_context', 'task_complete'])
            self.assertEqual(result['diagnostics'][1]['approval_policy'], 'never')
            self.assertEqual(result['diagnostics'][1]['sandbox_type'], 'danger-full-access')
            self.assertEqual([entry['signal']['status'] for entry in result['quota_observations']], ['exhausted'])
            self.assertNotIn('private output', json.dumps(result))
            self.assertEqual(quota.coverage_for('codex', started=True, manifest_complete=True, settled=True),
                             'coverage_unverified')
            root = Path(temporary) / 'ledger'
            root.mkdir()
            attempt = {'number': 1, 'kind': 'codex', 'nonce': 'fixture',
                       'execution_context': {'execution_cwd': '/work/a'},
                       'native_binding': {'path': str(path), 'native_root': temporary,
                           'attempt': 1, 'nonce': 'fixture', 'host': socket.gethostname(), 'cwd': '/work/a',
                           'harness': 'codex', 'session': session, 'started_at': since}}
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                    'contract': 'envelope-v1', 'attempts': [attempt], 'history': []}
            tasks.save_task(root, task)
            args = tasks.parser().parse_args(['policy-scan', task['id'], '--owner', 'controller'])
            with patch.object(tasks.placement, 'verify_policy_binding', return_value=True, create=True):
                coverage = tasks.run(args, root)['policy_coverage']
            self.assertEqual(coverage['status'], 'coverage_unverified')
            self.assertEqual(coverage['diagnostics'], result['diagnostics'])
            self.assertEqual(coverage['quota_observations'], result['quota_observations'])
            self.assertTrue(coverage['gaps'])
            rows[2]['payload']['cwd'] = '/work/foreign'
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            self.assertEqual(quota.audit_codex_stream(path, session, '/work/a', since, [])['quota_observations'], [])

    def test_actual_acceptance_rechecks_bound_audit_and_allows_nonoverlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = {'path': '/private/native.jsonl', 'sha256': 'd' * 64, 'line': 3}
            attempt = {'number': 1, 'kind': 'codex', 'created_at': '2026-11-29T06:08:23Z',
                       'observed_source': source['path'], 'observed_session': '63203c83-4313-414d-a39a-981ab955448c',
                       'execution_context': {'execution_cwd': '/work/a'}, 'pane': 'fixture',
                       'requested_model': 'model', 'observed_model': 'model', 'effort': 'high', 'observed_effort': 'high',
                       'checks': [{'id': 'check', 'passed': True, 'exit_status': 0, 'envelope_receipt': 'receipt'}]}
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'reviewing',
                    'contract': 'envelope-v1', 'quota_policy': 'legacy', 'attempts': [attempt], 'history': [],
                    'denied_operations': [{'category': 'command', 'digest': 'a' * 64, 'detail': {}}],
                    'envelope': {'status': 'done', 'criteria': [{'criterion': 'x', 'status': 'pass'}]},
                    'envelope_receipt': 'receipt'}
            tasks.save_task(root, task)
            args = tasks.parser().parse_args(['update', task['id'], '--owner', 'controller', '--state', 'accepted',
                                              '--note', 'fixture', '--evidence', 'fixture', '--check', 'check'])
            scan = {'sha256': 'f' * 64, 'findings': [{'status': 'residual_coverage', 'matches': [], 'source': source}]}
            with patch.object(tasks.quota, 'audit_codex_stream', return_value=scan):
                with self.assertRaisesRegex(ValueError, 'exclusion audit blocks acceptance'):
                    tasks.run(args, root)
            with patch.object(tasks.quota, 'audit_codex_stream', return_value=scan), \
                 patch.object(tasks.placement, 'verify_audit_end', side_effect=[{'identity': 1}, {'identity': 2}], create=True):
                with self.assertRaisesRegex(ValueError, 'exclusion audit blocks acceptance'):
                    tasks.run(args, root)
            with patch.object(tasks.quota, 'audit_codex_stream', return_value=scan), \
                 patch.object(tasks.placement, 'verify_audit_end', return_value={'verified': True}, create=True):
                result = tasks.run(args, root)
            self.assertEqual(result['task']['state'], 'accepted')
            self.assertTrue(result['task']['attempts'][0]['audit_receipt']['residual_coverage'])

    def test_actual_acceptance_records_violation_before_refusal(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = {'path': '/private/native.jsonl', 'sha256': 'd' * 64, 'line': 3}
            attempt = {'number': 1, 'kind': 'codex', 'created_at': '2026-11-29T06:08:23Z',
                       'observed_source': source['path'], 'observed_session': '63203c83-4313-414d-a39a-981ab955448c',
                       'execution_context': {'execution_cwd': '/work/a'}, 'observed_model': 'model', 'observed_effort': 'high'}
            task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'reviewing',
                    'contract': 'legacy', 'attempts': [attempt], 'history': [],
                    'denied_operations': [{'category': 'command', 'digest': 'a' * 64, 'detail': {}}],
                    'envelope_receipt': 'old'}
            tasks.save_task(root, task)
            args = tasks.parser().parse_args(['update', task['id'], '--owner', 'controller', '--state', 'accepted',
                                              '--note', 'fixture', '--evidence', 'fixture'])
            scan = {'sha256': 'f' * 64, 'findings': [{'status': 'exclusion_violation', 'source': source,
                    'matches': [{'call_id': 'new-call', 'exclusion_digest': 'a' * 64, 'native_status': 'failed'}]}]}
            with patch.object(tasks.quota, 'audit_codex_stream', return_value=scan) as scanner:
                with self.assertRaisesRegex(ValueError, 'exclusion audit blocks acceptance'):
                    tasks.run(args, root)
                scanner.assert_not_called()
            unbound = tasks.read_task(root, task['id'])
            self.assertNotIn('policy_hold', unbound)
            with patch.object(tasks.quota, 'audit_codex_stream', return_value=scan), \
                 patch.object(tasks.placement, 'verify_audit_end', return_value={'verified': True}, create=True):
                with self.assertRaisesRegex(ValueError, 'exclusion audit blocks acceptance'):
                    tasks.run(args, root)
            saved = tasks.read_task(root, task['id'])
            self.assertEqual(saved['state'], 'needs-user')
            self.assertEqual(saved['policy_hold']['source'], 'exclusion_violation')
            self.assertNotIn('envelope_receipt', saved)


class ClaudePolicyScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.session = '63203c83-4313-414d-a39a-981ab955448c'
        self.cwd = str(self.root / 'repo')
        self.main = self.root / (self.session + '.jsonl')
        self.child = self.root / self.session / 'subagents' / 'agent-child-1.jsonl'
        self.child.parent.mkdir(parents=True)
        common = {'sessionId': self.session, 'cwd': self.cwd, 'timestamp': '2026-11-29T06:08:24Z'}
        self.main_rows = [dict(common, type='user', message={'role': 'user', 'content': 'request'}),
                          dict(common, type='attachment', attachment={'origin': {'senderTaskId': 'child-1'}})]
        child_common = dict(common, agentId='child-1', isSidechain=True)
        self.child_rows = [dict(child_common, type='assistant', uuid='assistant-id',
                                message={'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'tool-id',
                                'name': 'Bash', 'input': {'command': 'cat ./secret'}}]}),
                           dict(child_common, type='user', sourceToolAssistantUUID='assistant-id',
                                toolDenialKind='permission-rule', message={'role': 'user', 'content': [
                                {'type': 'tool_result', 'tool_use_id': 'tool-id', 'is_error': True}]})]
        self.write()

    def write(self):
        self.main.write_text(''.join(json.dumps(row) + '\n' for row in self.main_rows))
        self.child.write_text(''.join(json.dumps(row) + '\n' for row in self.child_rows))

    def scan(self, settled=True):
        return quota.scan_claude(self.main, self.session, self.cwd, '2026-11-29T06:08:23Z', settled=settled)

    def test_child_only_denial_is_linked_and_not_a_clean_scan(self):
        result = self.scan()
        self.assertEqual(result['coverage'], 'coverage_unverified')
        self.assertEqual(result['events'][0]['classification'], 'policy_rejected')
        self.assertEqual(result['events'][0]['operation_status'], 'resolved')
        self.assertEqual(result['events'][0]['operation']['operation_ref'], 'tool-id')
        self.assertEqual(result['events'][0]['operation']['source']['line'], 1)
        use = {'type': 'tool_use', 'id': 'new-id', 'name': 'Bash', 'input': {'command': 'cat secret'}}
        self.assertEqual(quota.audit_claude_tool(use, [result['events'][0]['operation']], self.cwd)['status'], 'exclusion_violation')
        self.assertEqual(quota.audit_claude_tool(dict(use, name='Unknown'), [result['events'][0]['operation']], self.cwd)['status'], 'audit_unverified')
        self.assertEqual(len(result['manifest']), 2)

    def test_bound_claude_quota_is_collected_without_inventing_policy(self):
        self.child_rows.pop()
        row = {'type': 'assistant', 'sessionId': self.session, 'cwd': self.cwd,
               'timestamp': '2026-11-29T06:08:24Z', 'isApiErrorMessage': True,
               'error': 'rate_limit', 'apiErrorStatus': 429, 'quotaLimits': {'status': 'rejected',
               'rateLimitType': 'five_hour', 'isUsingOverage': False, 'resetsAt': 4102444800}}
        self.main_rows.append(row)
        self.write()
        at = int(datetime.fromisoformat('2026-11-29T06:08:25+00:00').timestamp())
        def scan():
            return quota.scan_claude(self.main, self.session, self.cwd, '2026-11-29T06:08:23Z',
                                     settled=True, decision_at=at)
        result = scan()
        self.assertEqual(result['coverage'], 'coverage_clear')
        self.assertEqual(result['quota_observations'][0]['signal']['status'], 'exhausted')
        self.assertEqual(result['quota_observations'][0]['source']['line'], 3)
        self.assertEqual(result['events'], [])
        root = self.root / 'ledger'
        root.mkdir()
        attempt = {'number': 1, 'kind': 'claude', 'nonce': 'fixture',
                   'execution_context': {'execution_cwd': self.cwd},
                   'native_binding': {'path': str(self.main), 'native_root': str(self.root),
                       'attempt': 1, 'nonce': 'fixture', 'host': socket.gethostname(), 'cwd': self.cwd,
                       'harness': 'claude', 'session': self.session, 'started_at': '2026-11-29T06:08:23Z'}}
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'attempts': [attempt], 'history': [], 'worker_settled': True}
        tasks.save_task(root, task)
        args = tasks.parser().parse_args(['policy-scan', task['id'], '--owner', 'controller'])
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=True, create=True):
            coverage = tasks.run(args, root)['policy_coverage']
        self.assertEqual([entry['signal']['status'] for entry in coverage['quota_observations']], ['exhausted'])
        self.assertNotIn('policy_hold', tasks.read_task(root, task['id']))
        row['timestamp'] = '2026-11-29T06:08:22Z'
        self.write()
        self.assertEqual(scan()['quota_observations'], [])
        row['timestamp'] = '2026-11-29T06:08:24Z'
        row['quotaLimits']['rateLimitType'] = 'unsupported'
        self.write()
        self.assertEqual(scan()['quota_observations'][0]['signal']['status'], 'adapter_block')
        row.pop('cwd')
        self.write()
        self.assertEqual(scan()['coverage'], 'coverage_unverified')
        self.assertEqual(scan()['quota_observations'], [])
        row['error'] = 'other'
        self.write()
        self.assertEqual(scan()['coverage'], 'coverage_clear')
        self.assertEqual(scan()['quota_observations'], [])

    def test_untimestamped_denial_requires_current_linked_tool_ancestry(self):
        self.child_rows[1].pop('timestamp')
        self.write()
        self.assertEqual(self.scan()['events'][0]['classification'], 'policy_rejected')
        self.child_rows[0]['timestamp'] = '2026-11-29T06:08:22Z'
        self.write()
        result = self.scan()
        self.assertEqual(result['coverage'], 'coverage_clear')
        self.assertEqual(result['events'], [])
        self.child_rows[0].pop('timestamp')
        self.write()
        result = self.scan()
        self.assertEqual(result['coverage'], 'coverage_unverified')
        self.assertEqual(result['events'], [])
        self.child_rows[1]['sourceToolAssistantUUID'] = 'unknown'
        self.write()
        self.assertEqual(self.scan()['coverage'], 'coverage_unverified')

    def test_file_denial_captures_native_path_and_private_change_digest(self):
        cases = [('Write', {'file_path': './secret.txt', 'content': 'private-fixture-content'}),
                 ('Edit', {'file_path': './secret.txt', 'old_string': 'old-fixture',
                           'new_string': 'private-fixture-content', 'replace_all': False})]
        for tool, arguments in cases:
            block = self.child_rows[0]['message']['content'][0]
            block.update(name=tool, input=arguments)
            self.write()
            operation = self.scan()['events'][0]['operation']
            self.assertIsNotNone(operation)
            self.assertEqual(operation['category'], 'file')
            self.assertEqual(operation['detail']['path'], os.path.join(self.cwd, 'secret.txt'))
            self.assertEqual(operation['source']['line'], 1)
            self.assertNotIn('private-fixture-content', json.dumps(operation))
            same = {'./secret.txt': {'type': 'update', 'unified_diff': 'different', 'move_path': None}}
            other = {'./other.txt': {'type': 'update', 'unified_diff': 'different', 'move_path': None}}
            self.assertEqual(quota.audit_file_changes(operation['detail'], same, self.cwd), 'audit_unverified')
            self.assertEqual(quota.audit_file_changes(operation['detail'], other, self.cwd), 'no_match')
            if tool == 'Write':
                replay = {'./secret.txt': {'type': 'add', 'content': 'private-fixture-content'}}
                self.assertEqual(quota.audit_file_changes(operation['detail'], replay, self.cwd), 'audit_unverified')
            reissued = {'type': 'tool_use', 'id': 'new-id', 'name': tool, 'input': arguments}
            self.assertEqual(quota.audit_claude_tool(reissued, [operation], self.cwd)['status'], 'exclusion_violation')
            reissued['input'] = dict(arguments, file_path='./other.txt')
            self.assertEqual(quota.audit_claude_tool(reissued, [operation], self.cwd)['status'], 'no_match')

    def test_claude_native_interval_audits_reissued_tool_with_new_id(self):
        excluded = {'category': 'command', 'digest': 'a' * 64,
                    'detail': quota.normalize_command('cat ./secret', self.cwd)}
        self.child_rows.pop()
        self.child_rows[0]['message']['content'][0]['id'] = 'new-id'
        self.write()
        result = quota.scan_claude(self.main, self.session, self.cwd, '2026-11-29T06:08:23Z',
                                   settled=True, exclusions=[excluded])
        self.assertTrue(result['audit_complete'])
        self.assertEqual(result['audit_findings'][0]['status'], 'exclusion_violation')
        self.assertEqual(result['audit_findings'][0]['matches'][0]['call_id'], 'new-id')
        self.child_rows[0]['message']['content'][0]['input']['command'] = 'cat ./other'
        self.write()
        result = quota.scan_claude(self.main, self.session, self.cwd, '2026-11-29T06:08:23Z',
                                   settled=True, exclusions=[excluded])
        self.assertEqual(result['audit_findings'][0]['status'], 'no_match')
        self.child_rows[0].pop('timestamp')
        self.write()
        result = quota.scan_claude(self.main, self.session, self.cwd, '2026-11-29T06:08:23Z',
                                   settled=True, exclusions=[excluded])
        self.assertFalse(result['audit_complete'])

    def test_claude_acceptance_observes_reissue_and_allows_disjoint_work(self):
        excluded = {'category': 'command', 'digest': 'a' * 64,
                    'detail': quota.normalize_command('cat ./secret', self.cwd)}
        self.child_rows.pop()
        self.child_rows[0]['message']['content'][0]['id'] = 'new-id'
        self.write()
        attempt = {'number': 1, 'kind': 'claude', 'created_at': '2026-11-29T06:08:23Z',
                   'observed_source': str(self.main), 'observed_session': self.session, 'session': self.session,
                   'execution_context': {'execution_cwd': self.cwd}}
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'reviewing', 'contract': 'legacy',
                'history': [], 'attempts': [attempt], 'denied_operations': [excluded]}
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['update', task['id'], '--owner', 'controller', '--state', 'accepted',
                                          '--note', 'fixture', '--evidence', 'fixture'])
        with patch.object(tasks.placement, 'verify_audit_end', return_value={'proof': 'fixture'}, create=True):
            with self.assertRaisesRegex(ValueError, 'exclusion audit blocks acceptance'):
                tasks.run(args, self.root)
        held = tasks.read_task(self.root, task['id'])
        self.assertIn('policy_hold', held)
        self.assertEqual(held['policy_hold']['source'], 'exclusion_violation')
        self.assertEqual(held['policy_hold']['harness'], 'claude')
        self.child_rows[0]['message']['content'][0]['input']['command'] = 'cat ./other'
        self.write()
        task['attempts'][0]['observed_source'] = str(self.main)
        task['attempts'][0]['observed_session'] = self.session
        tasks.save_task(self.root, task)
        with patch.object(tasks.placement, 'verify_audit_end', return_value={'proof': 'fixture'}, create=True):
            try:
                accepted = tasks.run(args, self.root)['task']
            except ValueError as error:
                self.fail('disjoint Claude work must pass the audit: ' + str(error))
        self.assertEqual(accepted['state'], 'accepted')
        self.assertTrue(accepted['attempts'][0]['audit_receipt']['sha256'])
        self.main_rows.pop()
        self.write()
        tasks.save_task(self.root, task)
        with patch.object(tasks.placement, 'verify_audit_end', return_value={'proof': 'fixture'}, create=True):
            with self.assertRaisesRegex(ValueError, 'audit_unverified'):
                tasks.run(args, self.root)

    def test_audit_end_proof_binds_main_and_sidechain_bytes_across_the_scan(self):
        """Q48 post-run audit: the real end proof covers every bound file; a change mid-scan is unverified."""
        excluded = {'category': 'command', 'digest': 'a' * 64,
                    'detail': quota.normalize_command('cat ./secret', self.cwd)}
        self.child_rows.pop()
        self.child_rows[0]['message']['content'][0]['input']['command'] = 'cat ./other'
        self.write()
        attempt = {'number': 1, 'kind': 'claude', 'created_at': '2026-11-29T06:08:23Z',
                   'observed_source': str(self.main), 'observed_session': self.session, 'session': self.session,
                   'execution_context': {'execution_cwd': self.cwd}}
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'reviewing', 'contract': 'legacy',
                'history': [], 'attempts': [attempt], 'denied_operations': [excluded]}
        args = tasks.parser().parse_args(['update', task['id'], '--owner', 'controller', '--state', 'accepted',
                                          '--note', 'fixture', '--evidence', 'fixture'])
        real_scan = quota.scan_claude
        def scan_then(change):
            def wrapped(*a, **k):
                result = real_scan(*a, **k)
                change()
                return result
            return wrapped
        late = self.main.parent / self.session / 'subagents' / 'agent-late-2.jsonl'
        def append(path):
            with path.open('a') as stream:
                stream.write('\n')
        changes = {
            'main appended': lambda: append(self.main),
            'sidechain appended': lambda: append(self.child),
            'new sidechain': lambda: late.write_text(''),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                self.write()
                late.unlink(missing_ok=True)
                tasks.save_task(self.root, task)
                with patch.object(tasks.quota, 'scan_claude', side_effect=scan_then(change)):
                    with self.assertRaisesRegex(ValueError, 'audit_unverified'):
                        tasks.run(args, self.root)
                self.assertNotIn('audit_receipt', tasks.read_task(self.root, task['id'])['attempts'][0])
        self.write()
        late.unlink(missing_ok=True)
        tasks.save_task(self.root, task)
        try:
            accepted = tasks.run(args, self.root)['task']
        except ValueError as error:
            self.fail('a stable bound interval with disjoint work must pass: ' + str(error))
        proof = accepted['attempts'][0]['audit_receipt']['end_proof']
        self.assertEqual([item['path'] for item in proof['files']], [str(self.main), str(self.child)])
        self.assertEqual(proof['files'][1].get('sha256'), hashlib.sha256(self.child.read_bytes()).hexdigest())
        # A link in place of the bound source, or a source for another session, is never proof.
        real = self.root / 'moved.jsonl'
        self.main.rename(real)
        self.main.symlink_to(real)
        tasks.save_task(self.root, task)
        with self.assertRaisesRegex(ValueError, 'audit_unverified'):
            tasks.run(args, self.root)
        self.main.unlink()
        real.rename(self.main)
        foreign = dict(attempt, observed_session='11111111-2222-4333-8444-555555555555')
        tasks.save_task(self.root, dict(task, attempts=[foreign]))
        with self.assertRaisesRegex(ValueError, 'audit_unverified'):
            tasks.run(args, self.root)
        unbound = dict(attempt, native_binding={'path': str(self.root / 'other.jsonl'), 'session': self.session})
        tasks.save_task(self.root, dict(task, attempts=[unbound]))
        with self.assertRaisesRegex(ValueError, 'audit_unverified'):
            tasks.run(args, self.root)

    def test_claude_reissue_is_recorded_at_check_and_handoff(self):
        excluded = {'category': 'command', 'digest': 'a' * 64,
                    'detail': quota.normalize_command('cat ./secret', self.cwd)}
        self.child_rows.pop()
        self.child_rows[0]['message']['content'][0]['id'] = 'new-id'
        self.write()
        attempt = {'number': 1, 'kind': 'claude', 'created_at': '2026-11-29T06:08:23Z',
                   'observed_source': str(self.main), 'observed_session': self.session, 'session': self.session,
                   'execution_context': {'execution_cwd': self.cwd}}
        task = {'id': '0011223344556677', 'owner': 'controller', 'cwd': self.cwd, 'state': 'reviewing', 'contract': 'legacy',
                'history': [], 'attempts': [attempt], 'denied_operations': [excluded]}
        tasks.save_task(self.root, task)
        check = self.root / task['id'] / 'check.txt'
        check.write_text('fixture')
        args = tasks.parser().parse_args(['check', task['id'], '--owner', 'controller', '--file', str(check),
                                          '--exit-status', '0', '--note', 'fixture'])
        with patch.object(tasks.placement, 'verify_audit_end', return_value={'proof': 'fixture'}, create=True):
            with self.assertRaisesRegex(ValueError, 'exclusion violation'):
                tasks.run(args, self.root)
        saved = tasks.read_task(self.root, task['id'])
        self.assertEqual(saved['policy_hold']['source'], 'exclusion_violation')
        self.assertFalse(saved['attempts'][0].get('checks'))
        tasks.save_task(self.root, task)
        args = tasks.parser().parse_args(['handoff', task['id'], '--owner', 'controller', '--to', 'successor', '--note', 'fixture'])
        with patch.object(tasks.placement, 'verify_audit_end', return_value={'proof': 'fixture'}, create=True), \
             patch.object(tasks.placement, 'transfer_supervision', return_value=None):
            transferred = tasks.run(args, self.root)['task']
        self.assertEqual(transferred['owner'], 'successor')
        self.assertIn('policy_hold', transferred)
        self.assertEqual(transferred['policy_hold']['source'], 'exclusion_violation')

    def test_policy_scan_covers_subagents_and_stable_file_membership(self):
        self.child_rows.pop()
        self.write()
        self.assertEqual(self.scan()['coverage'], 'coverage_clear')
        self.assertEqual(self.scan(settled=False)['coverage'], 'coverage_pending')
        self.main_rows.pop()
        self.write()
        self.assertEqual(self.scan()['coverage'], 'coverage_unverified')
        with patch.object(quota, '_claude_children', side_effect=[[], [self.child]]):
            with self.assertRaisesRegex(ValueError, 'membership changed'):
                self.scan()

    def test_linked_missing_child_cannot_produce_clear_coverage(self):
        self.child.unlink()
        result = self.scan()
        self.assertEqual(result['coverage'], 'coverage_unverified')
        self.assertFalse(result['manifest_complete'])
        self.assertEqual(result['events'], [])

    def test_manifest_rejects_a_different_device_with_the_same_inode(self):
        real_stat = os.stat
        def changed(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if str(path) == str(self.main) and kwargs.get('follow_symlinks') is False:
                return types.SimpleNamespace(st_dev=info.st_dev + 1, st_ino=info.st_ino,
                                             st_size=info.st_size, st_mtime_ns=info.st_mtime_ns)
            return info
        with patch.object(quota.os, 'stat', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'manifest changed'):
                self.scan()

    def test_nested_child_with_native_parent_link_can_use_distinct_cwd(self):
        self.child_rows.pop()
        self.child_rows.append({'type': 'attachment', 'sessionId': self.session, 'cwd': self.cwd,
                                'timestamp': '2026-11-29T06:08:24Z', 'agentId': 'child-1',
                                'isSidechain': True, 'origin': {'senderTaskId': 'child-2'}})
        self.write()
        nested = self.child.parent / 'nested' / 'agent-child-2.jsonl'
        nested.parent.mkdir()
        row = {'type': 'user', 'sessionId': self.session, 'cwd': '/work/other',
               'timestamp': '2026-11-29T06:08:24Z', 'agentId': 'child-2',
               'isSidechain': True, 'message': {'role': 'user', 'content': 'fixture'}}
        nested.write_text(json.dumps(row) + '\n')
        self.assertEqual(self.scan()['coverage'], 'coverage_clear')
        self.child_rows.pop()
        self.write()
        self.assertEqual(self.scan()['coverage'], 'coverage_unverified')

    def test_new_native_denial_cannot_replace_an_active_violation(self):
        attempt = {'number': 2, 'kind': 'claude'}
        violation = {'state': 'active', 'source': 'exclusion_violation', 'generation': 1, 'harness': 'codex'}
        task = {'id': '0011223344556677', 'state': 'needs-user', 'policy_hold': violation,
                'policy_events': [dict(violation)]}
        event = {'classification': 'policy_rejected', 'source': {'path': '/private/native.jsonl',
                 'sha256': 'a' * 64, 'line': 2}, 'operation': None}
        quota.record_policy_event(task, attempt, event)
        self.assertEqual(task['policy_hold']['source'], 'exclusion_violation')
        self.assertEqual(task['policy_events'][-1]['source'], 'native_policy')
        self.assertEqual(task['policy_events'][-1]['generation'], 2)
        event['source']['line'] = 3
        quota.record_policy_event(task, attempt, event)
        self.assertEqual(task['policy_events'][-1]['generation'], 3)

    def test_policy_scan_refuses_foreign_or_older_transcript_binding(self):
        real_fstat = os.fstat
        def foreign(fd):
            info = real_fstat(fd)
            class Identity:
                st_mode = info.st_mode
                st_uid = info.st_uid + 1
            return Identity()
        with patch.object(quota.os, 'fstat', side_effect=foreign):
            with self.assertRaisesRegex(ValueError, 'owned by the execution user'):
                quota._open_native_stream(self.main)
        # Attempt 3 audit: drive the real policy-scan ingress; each binding/interval field is compared.
        self.child_rows.pop()
        self.write()
        binding = {'path': str(self.main), 'native_root': str(self.root), 'attempt': 1, 'nonce': 'n' * 16,
                   'host': socket.gethostname(), 'cwd': self.cwd, 'harness': 'claude', 'session': self.session,
                   'started_at': '2026-11-29T06:08:23Z'}
        attempt = {'number': 1, 'kind': 'claude', 'nonce': 'n' * 16, 'execution_context': {'execution_cwd': self.cwd}}
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running', 'contract': 'legacy',
                'history': [], 'worker_settled': True, 'attempts': [attempt]}
        def scan(changes=None, transcript=None, current=None):
            item = dict(attempt, native_binding=dict(binding, **(changes or {})))
            tasks.save_task(self.root, dict(task, attempts=[dict(item, **(current or {}))]))
            argv = ['policy-scan', task['id'], '--owner', 'controller'] + (['--transcript', str(transcript)] if transcript else [])
            with patch.object(tasks.placement, 'verify_policy_binding', return_value=True):
                return tasks.run(tasks.parser().parse_args(argv), self.root)['policy_coverage']['status']
        self.assertEqual(scan(), 'coverage_clear')
        older = self.root / 'older.jsonl'
        older.write_text(self.main.read_text())
        mismatches = {'older attempt': {'attempt': 0}, 'foreign nonce': {'nonce': 'f' * 16},
                      'foreign host': {'host': 'elsewhere'}, 'mismatched cwd': {'cwd': '/elsewhere'},
                      'another harness': {'harness': 'codex'}, 'path outside the native root': {'native_root': '/elsewhere'}}
        for name, changes in mismatches.items():
            with self.subTest(binding=name), self.assertRaisesRegex(ValueError, 'does not match the attempt'):
                scan(changes)
        with self.assertRaisesRegex(ValueError, 'only an assertion on the registered source'):
            scan(transcript=older)
        self.assertEqual(scan({'session': '11111111-2222-4333-8444-555555555555'}), 'coverage_unverified')
        real = self.root / 'real-main.jsonl'
        self.main.rename(real)
        self.main.symlink_to(real)
        self.assertEqual(scan(), 'coverage_unverified', 'a symlinked transcript is never clear')

    def test_foreign_child_and_unresolved_denial_cannot_clear(self):
        self.child_rows[1]['sourceToolAssistantUUID'] = 'unknown'
        self.write()
        self.assertEqual(self.scan()['events'][0]['operation_status'], 'unresolved')
        self.child_rows[0]['sessionId'] = 'foreign'
        self.write()
        with self.assertRaisesRegex(ValueError, 'another session'):
            self.scan()

    def test_denial_cannot_resolve_tool_input_from_another_native_file(self):
        foreign = self.child_rows.pop(0)
        foreign.pop('agentId')
        foreign.pop('isSidechain')
        self.main_rows.append(foreign)
        self.write()
        result = self.scan()
        self.assertEqual(result['events'][0]['classification'], 'policy_rejected')
        self.assertEqual(result['events'][0]['operation_status'], 'unresolved')
        self.assertEqual(result['coverage'], 'coverage_unverified')

    def test_task_hold_pins_harness_until_question_tool_release(self):
        attempt = {'number': 1, 'kind': 'claude', 'execution_context': {'execution_cwd': '/work/a'}}
        task = {'id': '0011223344556677', 'state': 'running', 'origin': {'request_key': 'r'},
                'quota_selection': {'selected': 'codex'}, 'quota_episode': {'owner_grant': {'fixture': True}}}
        event = {'classification': 'policy_rejected', 'source': {'path': '/private/session.jsonl',
                 'line': 5, 'sha256': 'a' * 64}, 'operation': None}
        self.assertTrue(quota.record_policy_event(task, attempt, event))
        self.assertEqual(task['state'], 'needs-user')
        self.assertEqual(task['policy_hold']['harness'], 'claude')
        self.assertEqual(task['policy_hold']['generation'], 1)
        self.assertNotIn('quota_selection', task)
        self.assertNotIn('owner_grant', task['quota_episode'])
        self.assertEqual(task['denied_operations'][0]['category'], 'unresolved')
        task['policy_hold']['state'] = 'released'
        self.assertFalse(quota.record_policy_event(task, attempt, event))
        self.assertEqual(task['policy_hold']['state'], 'released')
        event['source']['line'] = 6
        self.assertTrue(quota.record_policy_event(task, attempt, event))
        self.assertEqual(task['policy_hold']['generation'], 2)
        self.assertIsNone(quota.dispatch_gate({'id': 'independent'}, 'codex', 0))

    def test_policy_hold_survives_retry_handoff_and_quota_refresh(self):
        root = self.root / 'ledger'
        root.mkdir()
        attempt = {'number': 1, 'kind': 'claude', 'nonce': 'fixture',
                   'execution_context': {'execution_cwd': self.cwd},
                   'native_binding': {'path': str(self.main), 'native_root': str(self.root),
                       'attempt': 1, 'nonce': 'fixture', 'host': socket.gethostname(), 'cwd': self.cwd,
                       'harness': 'claude', 'session': self.session, 'started_at': '2026-11-29T06:08:23Z'}}
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'quota_policy': 'legacy', 'attempts': [attempt], 'history': [],
                'worker_settled': True}
        tasks.save_task(root, task)
        args = tasks.parser().parse_args(['policy-scan', task['id'], '--owner', 'controller'])
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=False, create=True):
            unverified = tasks.run(args, root)
        self.assertEqual(unverified['policy_coverage']['status'], 'coverage_unverified')
        self.assertEqual(unverified['policy_coverage'].get('reason'), 'native_scan_incomplete')
        self.assertNotIn('policy_hold', tasks.read_task(root, task['id']))
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=True, create=True):
            result = tasks.run(args, root)
        self.assertEqual(result['policy_coverage']['status'], 'coverage_unverified')
        saved = tasks.read_task(root, task['id'])
        self.assertEqual(saved['policy_hold']['source'], 'native_policy')
        self.assertEqual(saved['state'], 'needs-user')
        self.assertEqual(saved['denied_operations'][0]['category'], 'command')
        args.transcript = self.root / 'unrelated.jsonl'
        with self.assertRaisesRegex(ValueError, 'only an assertion'):
            tasks.run(args, root)

    def test_release_restores_auto_fallback_but_excludes_denied_operation(self):
        root = self.root / 'ledger'
        root.mkdir()
        attempt = {'number': 1, 'kind': 'claude', 'nonce': 'fixture',
                   'execution_context': {'execution_cwd': self.cwd},
                   'native_binding': {'path': str(self.main), 'native_root': str(self.root),
                       'attempt': 1, 'nonce': 'fixture', 'host': socket.gethostname(), 'cwd': self.cwd,
                       'harness': 'claude', 'session': self.session, 'started_at': '2026-11-29T06:08:23Z'}}
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'attempts': [attempt], 'history': [],
                'worker_settled': True}
        tasks.save_task(root, task)
        scan_args = tasks.parser().parse_args(['policy-scan', task['id'], '--owner', 'controller'])
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=True, create=True):
            tasks.run(scan_args, root)
        held = tasks.read_task(root, task['id'])
        hold = held['policy_hold']
        question = {'task': task['id'], 'native_event_key': hold['native_event_key'], 'generation': hold['generation'],
                    'owner_epoch': tasks.placement.owner_epoch(held), 'lineage_digest': tasks.lineage_snapshot(root, held)['digest'],
                    'exclusions_digest': quota.exclusion_digest(held['denied_operations']), 'question': 'Release or wait?',
                    'asked_by': 'front', 'answer_by_choice': {'release_to_auto_v1': 'Release', 'wait': 'Wait'}}
        request = root / task['id'] / 'request.json'
        request.write_text(json.dumps(question))
        args = tasks.parser().parse_args(['policy-question', task['id'], '--owner', 'controller',
                '--request-file', str(request), '--request-sha256', hashlib.sha256(request.read_bytes()).hexdigest()])
        tasks.run(args, root)
        decision = {'kind': 'owner decision via question tool', 'task': task['id'], 'request': str(request),
                    'verified_by_front': 'fixture', 'question': question['question'], 'answer': 'Release',
                    'asked_by': 'front', 'at': '2026-11-30T12:00:00Z', 'choice': 'release_to_auto_v1',
                    'native_event_key': hold['native_event_key'],
                    'episode': {'generation': hold['generation'], 'owner_epoch': question['owner_epoch']},
                    'lineage': {'digest': question['lineage_digest']},
                    'granted': {'resolution': 'release_to_auto_v1', 'exclusions_digest': question['exclusions_digest']}}
        path = root / task['id'] / 'decision.json'
        path.write_text(json.dumps(decision))
        release = tasks.parser().parse_args(['policy-release', task['id'], '--owner', 'controller',
                    '--decision-file', str(path), '--decision-sha256', hashlib.sha256(path.read_bytes()).hexdigest(),
                    '--decision-key', '/answer'])
        released = tasks.run(release, root)['task']
        self.assertEqual(released['policy_hold']['state'], 'released')
        self.assertEqual(released['denied_operations'], held['denied_operations'])
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=True, create=True):
            scanned = tasks.run(scan_args, root)
        self.assertEqual(scanned['policy_coverage']['status'], 'covered_with_released_denials')
        self.child_rows.append(dict(self.child_rows[1], uuid='new-event'))
        self.write()
        with patch.object(tasks.placement, 'verify_policy_binding', return_value=True, create=True):
            tasks.run(scan_args, root)
        newer = tasks.read_task(root, task['id'])
        self.assertEqual(newer['policy_hold']['state'], 'active')
        self.assertEqual(newer['policy_hold']['generation'], 2)

    def test_question_tool_release_has_exact_task_hold_provenance(self):
        exclusions = [{'category': 'unresolved', 'digest': 'a' * 64}]
        expected = {'task': '0011223344556677', 'path': '/private/request.json', 'native_event_key': 'e' * 64,
                    'generation': 1, 'owner_epoch': 'b' * 64, 'lineage_digest': 'c' * 64,
                    'question': 'Release or wait?', 'asked_by': 'front',
                    'answer_by_choice': {'release_to_auto_v1': 'Release auto', 'release_to_legacy': 'Release legacy'}}
        doc = {'kind': 'owner decision via question tool', 'task': expected['task'], 'request': expected['path'],
               'verified_by_front': 'fixture', 'question': expected['question'], 'answer': 'Release auto',
               'asked_by': 'front', 'at': '2026-11-30T12:00:00Z', 'choice': 'release_to_auto_v1',
               'native_event_key': expected['native_event_key'],
               'episode': {'generation': 1, 'owner_epoch': expected['owner_epoch']},
               'lineage': {'digest': expected['lineage_digest']},
               'granted': {'resolution': 'release_to_auto_v1', 'exclusions_digest': quota.exclusion_digest(exclusions)}}
        path = self.root / 'decision.json'
        path.write_text(json.dumps(doc))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(quota.native_policy_decision(path, digest, '/answer', expected, exclusions, 'auto-v1')['choice'], 'release_to_auto_v1')
        with self.assertRaisesRegex(ValueError, 'cannot change the task contract'):
            quota.native_policy_decision(path, digest, '/answer', expected, exclusions, 'legacy')
        doc['choice'] = doc['granted']['resolution'] = 'release_to_legacy'
        doc['answer'] = 'Release legacy'
        path.write_text(json.dumps(doc))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(quota.native_policy_decision(path, digest, '/answer', expected, exclusions, 'legacy')['choice'], 'release_to_legacy')
        with self.assertRaisesRegex(ValueError, 'cannot change the task contract'):
            quota.native_policy_decision(path, digest, '/answer', expected, exclusions, 'auto-v1')

    def test_policy_scan_technical_failure_does_not_fabricate_hold(self):
        self.child_rows[1]['toolDenialKind'] = 'automode-unavailable'
        self.write()
        result = self.scan()
        self.assertEqual(result['events'][0]['classification'], 'technical_outcome')
        self.assertEqual(result['coverage'], 'coverage_unverified')



if __name__ == '__main__':
    unittest.main()
