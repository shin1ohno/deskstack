"""Native-shaped agy observation fixtures (no model CLI is invoked)."""
import json
import hashlib
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

import agy
import tasks

SESSION = '63203c83-4313-414d-a39a-981ab955448c'
SINCE = '2026-11-29T06:08:23+00:00'


class NativeEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cwd = self.root / 'repo'
        self.cwd.mkdir()
        self.transcript = self.root / 'brain' / SESSION / '.system_generated' / 'logs' / 'transcript.jsonl'
        self.transcript.parent.mkdir(parents=True)
        self.metadata = self.root / 'cache' / 'conversation_metadata.json'
        self.metadata.parent.mkdir()
        self.rows = [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': SINCE, 'content': '<USER_REQUEST>\nhello\n</USER_REQUEST>'},
            {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-29T06:08:24Z', 'model': 'gemini-4-hydrogen-high'},
        ]
        self.cache = {'conversations': {SESSION: {'summary': {'ID': SESSION, 'WorkspaceURIs': [self.cwd.as_uri()]}}}}
        self.write()

    def write(self):
        self.transcript.write_text(''.join(json.dumps(r) + '\n' for r in self.rows))
        self.metadata.write_text(json.dumps(self.cache))

    def identity(self):
        return agy.native_identity(self.transcript, self.metadata, self.cwd, 'hello', 'hello', SINCE)

    def test_native_launch_argument_order_and_resume(self):
        args = agy.launch_argv('agy', 'gemini-4-hydrogen-high', 'high', self.root / 'log', 'hello')
        self.assertEqual(args, ['agy', '--model', 'gemini-4-hydrogen-high', '--effort', 'high',
                                '--log-file', str(self.root / 'log'), '--prompt-interactive', 'hello'])
        self.assertEqual(agy.launch_argv('agy', 'gemini-4-hydrogen-high', 'high', self.root / 'log', 'hello', SESSION)[1:3], ['--conversation', SESSION])
        with self.assertRaises(ValueError):
            agy.launch_argv('agy', 'gemini-4-hydrogen-high', 'high', self.root / 'log', 'hello', 'invalid')

    def test_completed_model_and_effort(self):
        self.assertEqual(agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')['response_indexes'], [1])

    def test_wrong_session_and_request_refuse(self):
        self.cache['conversations'][SESSION]['summary']['ID'] = 'foreign'
        self.write()
        with self.assertRaises(ValueError):
            self.identity()
        self.cache['conversations'][SESSION]['summary']['ID'] = SESSION
        self.rows[0]['content'] = '<USER_REQUEST>\nwrong\n</USER_REQUEST>'
        self.write()
        with self.assertRaises(ValueError):
            self.identity()

    def test_observe_refuses_no_generation_and_mixed_pairs(self):
        self.rows.pop()
        self.write()
        with self.assertRaisesRegex(ValueError, 'does not match'):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')
        self.setUpFixtureData()
        self.rows[1]['status'] = 'PENDING'
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')
        self.rows[1]['status'] = 'DONE'
        self.rows.append(dict(self.rows[1], status='PENDING'))
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')
        self.rows.pop()
        self.rows.append(dict(self.rows[1], model='gemini-4-neon-high'))
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')

    def test_nonlocal_workspace_and_symlink_refuse(self):
        self.cache['conversations'][SESSION]['summary']['WorkspaceURIs'] = ['file://remote' + str(self.cwd)]
        self.write()
        with self.assertRaises(ValueError):
            self.identity()
        self.transcript.unlink()
        self.transcript.symlink_to(self.metadata)
        with self.assertRaises(OSError):
            self.identity()

    def test_reuse_requires_a_new_turn_even_for_identical_prompt(self):
        with self.assertRaises(ValueError):
            agy.native_identity(self.transcript, self.metadata, self.cwd, 'hello', 'hello', SINCE, reuse=True)
        self.rows.append(dict(self.rows[0], created_at='2026-11-29T06:08:30Z'))
        self.rows.append(dict(self.rows[1], created_at='2026-11-29T06:08:31Z'))
        self.write()
        identity = agy.native_identity(self.transcript, self.metadata, self.cwd, 'hello', 'hello', SINCE, reuse=True)
        self.assertEqual(agy.completed(identity, SINCE, 'gemini-4-hydrogen-high', 'high')['response_indexes'], [3])

    def test_later_unrelated_turn_cannot_supply_completion(self):
        self.rows[1]['type'] = 'GENERIC'
        self.rows.append(dict(self.rows[0], content='<USER_REQUEST>\nother\n</USER_REQUEST>'))
        self.rows.append(dict(self.rows[1], type='PLANNER_RESPONSE'))
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')

    def test_parent_symlink_and_oversize_refuse(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.transcript.parent, target_is_directory=True)
        with self.assertRaises(OSError):
            agy.read_regular(alias / self.transcript.name)
        with self.assertRaises(ValueError):
            agy.read_regular(self.transcript, limit=1)

    def test_transcript_limit_applies_per_record_and_hash_covers_all_bytes(self):
        raw = b'{"a":1}\n' * 10
        self.transcript.write_bytes(raw)
        records, digest = agy.read_json_lines(self.transcript, limit=8)
        self.assertEqual(records, [{'a': 1}] * 10)
        self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(ValueError, 'record exceeds'):
            agy.read_json_lines(self.transcript, limit=7)
        self.transcript.write_bytes(b'{"a":1}')
        with self.assertRaisesRegex(ValueError, 'incomplete record'):
            agy.read_json_lines(self.transcript)
        self.transcript.write_bytes(raw)
        real_stat = os.stat
        def replaced(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if Path(path) == self.transcript and kwargs.get('follow_symlinks') is False:
                return types.SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino + 1,
                                             st_size=info.st_size, st_mtime_ns=info.st_mtime_ns)
            return info
        with patch.object(agy.os, 'stat', side_effect=replaced):
            with self.assertRaisesRegex(ValueError, 'path changed'):
                agy.read_json_lines(self.transcript)
            with self.assertRaisesRegex(ValueError, 'path changed'):
                agy.read_regular(self.transcript)
        self.transcript.unlink()
        self.transcript.symlink_to(self.metadata)
        with self.assertRaises(OSError):
            agy.read_json_lines(self.transcript)

    def test_task_adapter_freezes_request_and_clears_failed_observation(self):
        root = self.root / 'ledger'
        root.mkdir()
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'history': [],
                'attempts': [{'kind': 'agy', 'route': 'herdr1', 'created_at': SINCE,
                              'model': 'gemini-4-hydrogen-high', 'effort': 'high',
                              'original_launch_request': {'prompt': 'hello'},
                              'turn_launch_request': {'prompt': 'hello'},
                              'execution_context': {'execution_cwd': str(self.cwd)}}]}
        tasks.save_task(root, task)
        argv = ['observe', task['id'], '--owner', 'controller', '--transcript', str(self.transcript)]
        with patch.object(tasks.placement, 'verify_agy_started', return_value={'pid': 1}, create=True):
            self.assertEqual(tasks.run(tasks.parser().parse_args(argv), root)['observed'],
                             {'model': 'gemini-4-hydrogen-high', 'effort': 'high'})
            with self.assertRaisesRegex(ValueError, 'frozen turn'):
                tasks.run(tasks.parser().parse_args(argv + ['--launch-prompt', 'wrong']), root)
        current = tasks.read_task(root, task['id'])['attempts'][-1]
        self.assertIsNone(current['observed_model'])
        self.assertIsNone(current['observed_effort'])
        self.assertEqual(current['original_launch_request']['prompt'], 'hello')

    def test_unsupported_agy_audit_is_pending_after_observation(self):
        root = self.root / 'ledger-audit'
        root.mkdir()
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'history': [],
                'denied_operations': [{'category': 'command', 'digest': 'a' * 64}],
                'attempts': [{'number': 1, 'kind': 'agy', 'route': 'herdr1', 'created_at': SINCE,
                              'model': 'gemini-4-hydrogen-high', 'effort': 'high',
                              'original_launch_request': {'prompt': 'hello'}, 'turn_launch_request': {'prompt': 'hello'},
                              'execution_context': {'execution_cwd': str(self.cwd)}}]}
        tasks.save_task(root, task)
        args = tasks.parser().parse_args(['observe', task['id'], '--owner', 'controller', '--transcript', str(self.transcript)])
        with patch.object(tasks.placement, 'verify_agy_started', return_value={'pid': 1}, create=True):
            result = tasks.run(args, root)
        self.assertIn('audit', result)
        self.assertEqual(result['audit'], 'audit_unverified')
        saved = tasks.read_task(root, task['id'])
        self.assertTrue(saved['audit_pending'])
        self.assertNotIn('policy_hold', saved)

    def test_observe_requires_native_uuid_and_matching_cache_identity(self):
        invalid = self.transcript.parent.parent.parent.parent / 'BAD-UUID' / '.system_generated' / 'logs'
        invalid.mkdir(parents=True)
        candidate = invalid / 'transcript.jsonl'
        candidate.write_text(self.transcript.read_text())
        self.cache['conversations']['BAD-UUID'] = {'summary': {'ID': 'BAD-UUID', 'WorkspaceURIs': [self.cwd.as_uri()]}}
        self.write()
        with self.assertRaises(ValueError):
            agy.native_identity(candidate, self.metadata, self.cwd, 'hello', 'hello', SINCE)
        self.cache['conversations'][SESSION]['summary']['ID'] = 'different'
        self.write()
        with self.assertRaises(ValueError):
            self.identity()

    def test_observe_requires_native_local_workspace_uri(self):
        for uri in ('file://remote' + str(self.cwd), 'https://sample.example/repo',
                    self.cwd.as_uri() + '/..', self.root.as_uri(), ''):
            self.cache['conversations'][SESSION]['summary']['WorkspaceURIs'] = [uri]
            self.write()
            with self.subTest(uri=uri), self.assertRaises((ValueError, FileNotFoundError)):
                self.identity()

    def test_observe_requires_exact_first_launch_prompt(self):
        for content in ('<USER_REQUEST>hello</USER_REQUEST>',
                        '<USER_REQUEST>\nhello\n</USER_REQUEST><USER_REQUEST>\nx\n</USER_REQUEST>',
                        '<USER_REQUEST>\nhello \n</USER_REQUEST>'):
            self.rows[0]['content'] = content
            self.write()
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.identity()
        self.rows[0]['content'] = '<USER_REQUEST>\nhello\n</USER_REQUEST>'
        self.rows[0]['source'] = 'MODEL'
        self.write()
        with self.assertRaises(ValueError):
            self.identity()

    def test_observe_counts_only_new_completed_model_responses(self):
        for field, value in [('source', 'USER_EXPLICIT'), ('type', 'GENERIC'),
                             ('status', 'PENDING'), ('created_at', '2020-01-01T00:00:00Z'), ('created_at', SINCE)]:
            old = self.rows[1][field]
            self.rows[1][field] = value
            self.write()
            with self.subTest(field=field), self.assertRaises(ValueError):
                agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')
            self.rows[1][field] = old
        self.rows[1]['created_at'] = '2026-11-29T06:08:24'
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')

    def test_observe_requires_model_and_validated_variant_effort(self):
        self.rows[1].pop('model')
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')
        self.rows[1]['model'] = 'gemini-4-hydrogen-high'
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'medium')

    def test_native_transcript_and_metadata_file_guards(self):
        def refused():
            try:
                self.identity()
            except ValueError:
                return
            except OSError as error:
                self.fail('non-regular native evidence escaped the bounded-file guard: ' + str(error))
            self.fail('non-regular native evidence was accepted')
        self.metadata.unlink()
        os.mkfifo(self.metadata)
        refused()
        self.metadata.unlink()
        self.metadata.mkdir()
        refused()
        self.metadata.rmdir()
        self.write()
        self.transcript.unlink()
        self.transcript.mkdir()
        refused()

    def test_agy_resume_requires_matching_current_turn_before_new_response(self):
        self.rows.append(dict(self.rows[0], created_at='2026-11-29T06:08:30Z',
                              content='<USER_REQUEST>\nother\n</USER_REQUEST>'))
        self.rows.append(dict(self.rows[1], created_at='2026-11-29T06:08:31Z'))
        self.write()
        with self.assertRaises(ValueError):
            agy.native_identity(self.transcript, self.metadata, self.cwd, 'hello', 'correction', SINCE, reuse=True)
        self.rows[-2]['content'] = '<USER_REQUEST>\ncorrection\n</USER_REQUEST>'
        self.rows[-1]['created_at'] = '2026-11-29T06:08:29Z'
        self.write()
        identity = agy.native_identity(self.transcript, self.metadata, self.cwd, 'hello', 'correction', SINCE, reuse=True)
        with self.assertRaises(ValueError):
            agy.completed(identity, SINCE, 'gemini-4-hydrogen-high', 'high')

    def test_every_reobserve_failure_revokes_previous_model_effort(self):
        root = self.root / 'ledger'
        root.mkdir()
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'history': [],
                'attempts': [{'kind': 'agy', 'route': 'herdr1', 'created_at': SINCE,
                              'model': 'gemini-4-hydrogen-high', 'effort': 'high',
                              'original_launch_request': {'prompt': 'hello'},
                              'turn_launch_request': {'prompt': 'hello'},
                              'execution_context': {'execution_cwd': str(self.cwd)}}]}
        argv = ['observe', task['id'], '--owner', 'controller', '--transcript', str(self.transcript)]
        for problem in ('file', 'json', 'schema', 'identity', 'pair'):
            self.setUpFixtureData()
            task['attempts'][0]['observed_model'] = 'stale'
            task['attempts'][0]['observed_effort'] = 'high'
            tasks.save_task(root, task)
            if problem == 'file': self.transcript.unlink()
            if problem == 'json': self.transcript.write_text('{')
            if problem == 'schema': self.metadata.write_text('{}')
            if problem == 'identity':
                self.cache['conversations'][SESSION]['summary']['ID'] = 'foreign'
                self.write()
            if problem == 'pair':
                self.rows[1]['model'] = 'gemini-4-neon-high'
                self.write()
            with self.subTest(problem=problem), patch.object(tasks.placement, 'verify_agy_started', return_value={'pid': 1}, create=True):
                with self.assertRaises((ValueError, OSError)):
                    tasks.run(tasks.parser().parse_args(argv), root)
                attempt = tasks.read_task(root, task['id'])['attempts'][0]
                self.assertIsNone(attempt['observed_model'])
                self.assertIsNone(attempt['observed_effort'])

    def setUpFixtureData(self):
        self.rows = [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'created_at': SINCE, 'content': '<USER_REQUEST>\nhello\n</USER_REQUEST>'},
            {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-29T06:08:24Z', 'model': 'gemini-4-hydrogen-high'},
        ]
        self.cache = {'conversations': {SESSION: {'summary': {'ID': SESSION, 'WorkspaceURIs': [self.cwd.as_uri()]}}}}
        self.write()

    def test_settle_uuid_requires_native_identity_before_reuse(self):
        native = self.root / '.gemini' / 'antigravity-cli'
        transcript = native / 'brain' / SESSION / '.system_generated' / 'logs' / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps(self.rows[0]) + '\n')
        metadata = native / 'cache' / 'conversation_metadata.json'
        metadata.parent.mkdir()
        metadata.write_text(json.dumps(self.cache))
        root = self.root / 'ledger'
        root.mkdir()
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'needs-user',
                'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'history': [],
                'attempts': [{'number': 1, 'kind': 'agy', 'route': 'herdr1', 'created_at': SINCE,
                              'model': 'gemini-4-hydrogen-high', 'effort': 'high',
                              'original_launch_request': {'prompt': 'hello'},
                              'turn_launch_request': {'prompt': 'hello'},
                              'execution_context': {'execution_cwd': str(self.cwd)}}]}
        tasks.save_task(root, task)
        args = tasks.parser().parse_args(['settle', task['id'], '--owner', 'controller', '--note', 'stopped',
                                          '--evidence', 'fixture', '--session-id', SESSION])
        with patch.object(tasks.Path, 'home', return_value=self.root), \
             patch.object(tasks.placement, 'verify_agy_settlement', return_value={'receipt': 'fixture', 'attribution_scan': {'evidence_class': tasks.placement.SETTLEMENT_EVIDENCE_CLASS, 'attributed_live_pids': [], 'counts': {'seen': 1, 'stat_readable': 1, 'cmdline_readable': 1, 'unreadable': 0, 'vanished': 0}}}, create=True):
            tasks.run(args, root)
        saved = tasks.read_task(root, task['id'])['attempts'][0]
        self.assertEqual(saved['identity_verified']['session'], SESSION)
        self.assertEqual(saved['native_session'], SESSION)
        self.assertIsNone(saved.get('observed_model'))
        self.assertIsNone(saved.get('observed_effort'))
        self.cache['conversations'][SESSION]['summary']['ID'] = 'foreign'
        metadata.write_text(json.dumps(self.cache))
        tasks.save_task(root, task)
        with patch.object(tasks.Path, 'home', return_value=self.root), \
             patch.object(tasks.placement, 'verify_agy_settlement', return_value={'receipt': 'fixture', 'attribution_scan': {'evidence_class': tasks.placement.SETTLEMENT_EVIDENCE_CLASS, 'attributed_live_pids': [], 'counts': {'seen': 1, 'stat_readable': 1, 'cmdline_readable': 1, 'unreadable': 0, 'vanished': 0}}}, create=True):
            with self.assertRaisesRegex(ValueError, 'cache session mismatch'):
                tasks.run(args, root)
        self.assertNotIn('native_session', tasks.read_task(root, task['id'])['attempts'][0])

    def test_rebind_invalidated_session_cannot_be_observed(self):
        root = self.root / 'ledger'
        root.mkdir()
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'quota_policy': 'auto-v1',
                'history': [{'rebind': {}, 'previous_observation': {'observed_session': SESSION}}],
                'attempts': [{'kind': 'agy', 'route': 'herdr1', 'created_at': SINCE,
                              'model': 'gemini-4-hydrogen-high', 'effort': 'high',
                              'original_launch_request': {'prompt': 'hello'},
                              'turn_launch_request': {'prompt': 'hello'},
                              'execution_context': {'execution_cwd': str(self.cwd)}}]}
        tasks.save_task(root, task)
        args = tasks.parser().parse_args(['observe', task['id'], '--owner', 'controller',
                                          '--transcript', str(self.transcript)])
        with patch.object(tasks.placement, 'verify_agy_started', return_value={'pid': 1}, create=True):
            with self.assertRaisesRegex(ValueError, 'invalidated by rebind'):
                tasks.run(args, root)

    def test_only_five_owner_variants_can_be_observed(self):
        for name, effort in agy.VARIANTS.items():
            self.assertEqual(agy.variant(name, effort), (name, effort))
        self.assertEqual(len(agy.VARIANTS), 5)
        forbidden = [('gemini-4-hydrogen-xhigh', 'xhigh'), ('gemini-4-neon-low', 'low'),
                     ('gemini-4-neon-medium', 'medium'), ('gemini-4-flash', 'high'), ('gemini-4-carbon', 'high'),
                     ('gemini-4-argon', 'high'), ('gemini-pro-orchestrator', 'high'), ('claude-opus-4', 'high'),
                     ('gpt-6.1-sol', 'high'), ('gemini-4-hydrogen-high', 'max'), ('gemini-4-neon-xhigh', 'ultra')]
        for name, effort in forbidden:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'unsupported agy model'):
                agy.variant(name, effort)
        # A model the native `models` listing advertises is still refused.
        executable = self.root / 'native-agy'
        executable.write_bytes(b'inert native fixture')
        listing = self.root / 'catalog.json'
        listing.write_text(json.dumps({'schema': 'agy-catalog-v1', 'executable': str(executable),
                                       'executable_stat': agy.stat_identity(executable.stat()),
                                       'models': [{'id': 'gemini-4-hydrogen-xhigh', 'label': 'Gemini 4 Hydrogen (XHigh)'},
                                                  {'id': 'gemini-pro-orchestrator', 'label': 'Orchestrator'}]}))
        for name, effort in (('gemini-4-hydrogen-xhigh', 'xhigh'), ('gemini-pro-orchestrator', 'high')):
            with self.subTest(listed=name), self.assertRaisesRegex(ValueError, 'unsupported agy model'):
                agy.catalog(listing, name, effort)
        # Explicitly synthetic: requested Orchestrator while the native response is Hydrogen high.
        with self.assertRaisesRegex(ValueError, 'unsupported agy model'):
            agy.completed(self.identity(), SINCE, 'gemini-pro-orchestrator', 'high')
        self.rows[1]['model'] = 'gemini-pro-orchestrator'
        self.write()
        with self.assertRaises(ValueError):
            agy.completed(self.identity(), SINCE, 'gemini-4-hydrogen-high', 'high')

    def ledger_task(self, root, **attempt):
        task = {'id': '0011223344556677', 'owner': 'controller', 'state': 'running',
                'contract': 'envelope-v1', 'quota_policy': 'auto-v1', 'history': [],
                'attempts': [dict({'number': 1, 'kind': 'agy', 'route': 'herdr1', 'created_at': SINCE,
                                   'model': 'gemini-4-hydrogen-high', 'requested_model': 'gemini-4-hydrogen-high',
                                   'effort': 'high', 'pane': 'w1:p2',
                                   'original_launch_request': {'prompt': 'hello'},
                                   'turn_launch_request': {'prompt': 'hello'},
                                   'execution_context': {'execution_cwd': str(self.cwd)}}, **attempt)]}
        tasks.save_task(root, task)
        return task

    def observe(self, root, task, *extra):
        argv = ['observe', task['id'], '--owner', 'controller', '--transcript', str(self.transcript), *extra]
        with patch.object(tasks.placement, 'verify_agy_started', return_value={'pid': 1}, create=True):
            return tasks.run(tasks.parser().parse_args(argv), root)

    def observed(self, root, task, *extra):
        """A positive control: a refusal here is a behavioral failure, not an error."""
        try:
            return self.observe(root, task, *extra)
        except (ValueError, OSError) as error:
            self.fail('valid native observation was refused: ' + str(error))

    def test_rebind_and_resume_keep_native_session_and_fresh_turn(self):
        root = self.root / 'ledger'
        root.mkdir()
        task = self.ledger_task(root)
        self.assertEqual(self.observed(root, task)['observed']['model'], 'gemini-4-hydrogen-high')
        saved = tasks.read_task(root, task['id'])
        self.assertEqual(saved['attempts'][0]['observed_session'], SESSION)
        # A rebind invalidates the old native session for every later observation.
        saved['history'].append({'rebind': {}, 'previous_observation': {'observed_session': SESSION}})
        tasks.save_task(root, saved)
        with self.assertRaisesRegex(ValueError, 'invalidated by rebind'):
            self.observe(root, saved)
        self.assertIsNone(tasks.read_task(root, task['id'])['attempts'][0]['observed_model'])
        # A resumed attempt keeps the same UUID and needs a fresh turn after its own start.
        resumed = self.ledger_task(root)
        second = dict(resumed['attempts'][0], number=2, reuse=True, resume_session=SESSION,
                      created_at='2026-11-29T06:08:25+00:00', turn_launch_request={'prompt': 'correction'})
        second.pop('original_launch_request')
        resumed['attempts'].append(second)
        tasks.save_task(root, resumed)
        with self.assertRaises(ValueError):
            self.observe(root, resumed)
        self.assertIsNone(tasks.read_task(root, task['id'])['attempts'][1].get('observed_model'))
        self.rows.append({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                          'created_at': '2026-11-29T06:08:30Z', 'content': '<USER_REQUEST>\ncorrection\n</USER_REQUEST>'})
        self.rows.append(dict(self.rows[1], created_at='2026-11-29T06:08:31Z'))
        self.write()
        self.assertEqual(self.observed(root, resumed)['observed']['model'], 'gemini-4-hydrogen-high')
        self.assertEqual(tasks.read_task(root, task['id'])['attempts'][1]['observed_session'], SESSION)
        # A foreign UUID for the resumed attempt is refused even with valid native content.
        foreign = tasks.read_task(root, task['id'])
        foreign['attempts'][1]['resume_session'] = '00000000-0000-4000-8000-000000000000'
        tasks.save_task(root, foreign)
        with self.assertRaisesRegex(ValueError, 'resumed session identity changed'):
            self.observe(root, foreign)
        self.assertIsNone(tasks.read_task(root, task['id'])['attempts'][1]['observed_model'])

    def test_agy_observe_expected_prompt_is_frozen_not_cli_argument(self):
        root = self.root / 'ledger'
        root.mkdir()
        task = self.ledger_task(root)
        self.rows[0]['content'] = '<USER_REQUEST>\nother\n</USER_REQUEST>'
        self.write()
        for extra in ((), ('--launch-prompt', 'other')):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.observe(root, task, *extra)
            attempt = tasks.read_task(root, task['id'])['attempts'][0]
            self.assertIsNone(attempt['observed_model'])
            self.assertNotIn('observed_agy_proof', attempt)
            self.assertEqual(attempt['original_launch_request']['prompt'], 'hello')
        self.setUpFixtureData()
        with self.assertRaisesRegex(ValueError, 'does not match frozen turn'):
            self.observe(root, task, '--launch-prompt', 'other')
        self.assertIsNone(tasks.read_task(root, task['id'])['attempts'][0]['observed_model'])
        self.assertEqual(self.observed(root, task, '--launch-prompt', 'hello')['observed']['effort'], 'high')
        # Resume: the original first prompt stays A while the distinct current turn must match.
        resumed = tasks.read_task(root, task['id'])
        second = dict(resumed['attempts'][0], number=2, reuse=True, resume_session=SESSION,
                      created_at='2026-11-29T06:08:25+00:00', turn_launch_request={'prompt': 'correction'})
        for key in ('original_launch_request', 'observed_model', 'observed_effort', 'observed_agy_proof'):
            second.pop(key, None)
        resumed['attempts'].append(second)
        tasks.save_task(root, resumed)
        self.rows.append({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                          'created_at': '2026-11-29T06:08:30Z', 'content': '<USER_REQUEST>\ncorrection\n</USER_REQUEST>'})
        self.rows.append(dict(self.rows[1], created_at='2026-11-29T06:08:31Z'))
        self.write()
        self.assertEqual(self.observed(root, resumed, '--launch-prompt', 'correction')['observed']['model'],
                         'gemini-4-hydrogen-high')
        saved = tasks.read_task(root, task['id'])
        self.assertEqual(saved['attempts'][0]['original_launch_request']['prompt'], 'hello')
        self.assertEqual(saved['attempts'][1]['turn_launch_request']['prompt'], 'correction')

    def test_accept_requires_matching_observation_envelope_and_check(self):
        root = self.root / 'ledger'
        root.mkdir()
        task = self.ledger_task(root)
        task['state'] = 'reviewing'
        evidence = root / task['id'] / 'check.log'
        evidence.write_text('pass\n')
        task['envelope'] = {'status': 'done', 'criteria': [{'criterion': 'c', 'status': 'pass'}]}
        task['envelope_receipt'] = 'receipt-1'
        task['attempts'][0].update(observed_model='gemini-4-hydrogen-high', observed_effort='high',
                                   checks=[{'id': 'check-1', 'exit_status': 0, 'passed': True,
                                            'envelope_receipt': 'receipt-1', 'file': str(evidence)}])
        def accept(document, check='check-1'):
            tasks.save_task(root, document)
            argv = ['update', document['id'], '--owner', 'controller', '--state', 'accepted',
                    '--note', 'verified', '--evidence', 'check-1', '--check', check]
            with patch.object(tasks.placement, 'verify_started_receipt', return_value=True):
                return tasks.run(tasks.parser().parse_args(argv), root)
        import copy
        cases = {
            'requested/observed model': lambda t: t['attempts'][0].update(observed_model='gemini-4-neon-high'),
            'requested/observed effort': lambda t: t['attempts'][0].update(observed_effort='medium'),
            'unobserved': lambda t: t['attempts'][0].update(observed_model=None, observed_effort=None),
            'missing envelope': lambda t: t.pop('envelope'),
            'incomplete envelope': lambda t: t['envelope'].update(status='blocked'),
            'failing criterion': lambda t: t['envelope']['criteria'][0].update(status='fail'),
            'missing check': lambda t: t['attempts'][0].update(checks=[]),
            'stale check': lambda t: t['attempts'][0]['checks'][0].update(envelope_receipt='older'),
            'failed check': lambda t: t['attempts'][0]['checks'][0].update(exit_status=1),
        }
        for name, change in cases.items():
            document = copy.deepcopy(task)
            change(document)
            with self.subTest(case=name), self.assertRaises(ValueError):
                accept(document)
            self.assertEqual(tasks.read_task(root, task['id'])['state'], 'reviewing')
        with self.assertRaisesRegex(ValueError, 'pass --check'):
            accept(copy.deepcopy(task), check='other')
        try:
            accept(copy.deepcopy(task))
        except ValueError as error:
            self.fail('valid agy acceptance was refused: ' + str(error))
        self.assertEqual(tasks.read_task(root, task['id'])['state'], 'accepted')

    def test_observe_falls_back_to_conversation_summaries_db(self):
        import sqlite3
        self.cache['conversations'] = {}
        self.write()
        with self.assertRaisesRegex(ValueError, 'invalid native evidence schema'):
            self.identity()
        db_path = self.metadata.parent.parent / 'conversation_summaries.db'
        conn = sqlite3.connect(db_path)
        conn.execute('CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, workspace_uris text NOT NULL)')
        conn.execute('INSERT INTO conversation_summaries VALUES (?, ?)',
                     (SESSION, json.dumps([self.cwd.as_uri()])))
        conn.commit()
        conn.close()
        result = self.identity()
        self.assertEqual(result['session'], SESSION)
        self.assertEqual(result['cwd'], str(self.cwd.resolve()))
        other_db = self.root / 'foreign.db'
        db_path.replace(other_db)
        db_path.symlink_to(other_db)
        with self.assertRaises((ValueError, OSError)):
            self.identity()

    def test_observe_accepts_unrecorded_workspace_only_with_other_evidence(self):
        for uris in (None, []):
            with self.subTest(uris=uris):
                self.setUpFixtureData()
                summary = self.cache['conversations'][SESSION]['summary']
                summary['WorkspaceURIs'] = uris
                self.write()
                try:
                    identity = self.identity()
                except ValueError as error:
                    self.fail('unrecorded native workspace was refused: ' + str(error))
                self.assertEqual((identity['session'], identity['cwd']), (SESSION, str(self.cwd.resolve())))
                self.assertEqual(agy.completed(identity, SINCE, 'gemini-4-hydrogen-high', 'high')['response_indexes'], [1])
                # The fallback still validates the execution cwd itself.
                alias = self.root / 'cwd-alias'
                if not alias.is_symlink():
                    alias.symlink_to(self.cwd, target_is_directory=True)
                for cwd in (self.root / 'absent', alias, self.cwd / '..' / 'repo', Path('repo')):
                    with self.subTest(cwd=cwd), self.assertRaises((ValueError, FileNotFoundError)):
                        agy.native_identity(self.transcript, self.metadata, cwd, 'hello', 'hello', SINCE)
                with self.assertRaisesRegex(ValueError, 'original native request mismatch'):
                    agy.native_identity(self.transcript, self.metadata, self.cwd, 'other', 'other', SINCE)
                with self.assertRaisesRegex(ValueError, 'predates reservation'):
                    agy.native_identity(self.transcript, self.metadata, self.cwd, 'hello', 'hello',
                                        '2026-11-29T06:08:24+00:00')
                summary['ID'] = 'foreign'
                self.write()
                with self.assertRaisesRegex(ValueError, 'cache session mismatch'):
                    self.identity()
        # Every recorded value is still validated, and a missing or malformed field is not "unrecorded".
        for uris in ([self.root.as_uri()], ['file://remote' + str(self.cwd)], [None], [''], '', {}, 0, False):
            self.setUpFixtureData()
            self.cache['conversations'][SESSION]['summary']['WorkspaceURIs'] = uris
            self.write()
            with self.subTest(refused=uris), self.assertRaises(ValueError):
                self.identity()
        self.setUpFixtureData()
        del self.cache['conversations'][SESSION]['summary']['WorkspaceURIs']
        self.write()
        with self.assertRaisesRegex(ValueError, 'invalid native evidence schema'):
            self.identity()

    def test_observe_accepts_unrecorded_workspace_in_conversation_summaries_db(self):
        import sqlite3
        self.cache['conversations'] = {}
        self.write()
        conn = sqlite3.connect(self.metadata.parent.parent / 'conversation_summaries.db')
        self.addCleanup(conn.close)
        conn.execute('CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, workspace_uris text NOT NULL)')
        conn.execute('INSERT INTO conversation_summaries VALUES (?, ?)', (SESSION, ''))
        conn.commit()
        for stored in ('', 'null', '[]'):
            conn.execute('UPDATE conversation_summaries SET workspace_uris = ?', (stored,))
            conn.commit()
            with self.subTest(stored=stored):
                try:
                    self.assertEqual(self.identity()['cwd'], str(self.cwd.resolve()))
                except ValueError as error:
                    self.fail('unrecorded native workspace was refused: ' + str(error))
        for stored in (json.dumps([self.root.as_uri()]), 'not json'):
            conn.execute('UPDATE conversation_summaries SET workspace_uris = ?', (stored,))
            conn.commit()
            with self.subTest(stored=stored), self.assertRaises(ValueError):
                self.identity()

    def test_observe_reads_transcript_full_when_compact_truncates_prompt(self):
        long_prompt = 'HEAD ' + ('x' * 3000) + ' MIDDLE ' + ('y' * 3000) + ' TAIL'
        full_content = '<USER_REQUEST>\n' + long_prompt + '\n</USER_REQUEST>'
        prefix = full_content[:400]
        suffix = full_content[-400:]
        omitted = len(full_content.encode()) - len(prefix.encode()) - len(suffix.encode())
        compact_content = prefix + f'\n<truncated {omitted} bytes>\n' + suffix
        self.rows[0] = {
            'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
            'step_index': 0, 'created_at': SINCE,
            'truncated_fields': ['content'], 'content': compact_content,
        }
        self.write()
        # Without transcript_full.jsonl, the truncated prompt must refuse.
        with self.assertRaisesRegex(ValueError, 'original native request mismatch'):
            agy.native_identity(self.transcript, self.metadata, self.cwd, long_prompt, long_prompt, SINCE)
        full_path = self.transcript.with_name('transcript_full.jsonl')
        full_rows = [
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'step_index': 0, 'created_at': SINCE, 'content': full_content},
            self.rows[1],
        ]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in full_rows))
        try:
            identity = agy.native_identity(self.transcript, self.metadata, self.cwd, long_prompt, long_prompt, SINCE)
        except (ValueError, OSError) as error:
            self.fail('valid truncated transcript_full fallback was refused: ' + str(error))
        self.assertEqual(identity['session'], SESSION)
        self.assertIn('transcript_full_sha256', identity)
        self.assertEqual(agy.completed(identity, SINCE, 'gemini-4-hydrogen-high', 'high')['response_indexes'], [1])
        # Resumed turn truncation is also hydrated from transcript_full.jsonl.
        turn2_prompt = 'RESUME_HEAD ' + ('z' * 4000) + ' RESUME_TAIL'
        turn2_full = '<USER_REQUEST>\n' + turn2_prompt + '\n</USER_REQUEST>'
        turn2_compact = turn2_full[:200] + '\n<truncated 3600 bytes>\n' + turn2_full[-200:]
        self.rows.extend([
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'step_index': 2, 'created_at': '2026-11-29T06:08:30Z',
             'truncated_fields': ['content'], 'content': turn2_compact},
            dict(self.rows[1], step_index=3, created_at='2026-11-29T06:08:31Z'),
        ])
        full_rows.extend([
            {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
             'step_index': 2, 'created_at': '2026-11-29T06:08:30Z', 'content': turn2_full},
            dict(self.rows[1], step_index=3, created_at='2026-11-29T06:08:31Z'),
        ])
        self.write()
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in full_rows))
        try:
            resumed = agy.native_identity(self.transcript, self.metadata, self.cwd, long_prompt, turn2_prompt, SINCE, reuse=True)
        except (ValueError, OSError) as error:
            self.fail('valid resumed truncated transcript_full fallback was refused: ' + str(error))
        self.assertEqual(agy.completed(resumed, SINCE, 'gemini-4-hydrogen-high', 'high')['response_indexes'], [3])
        # End-to-end tasks.py observe succeeds with truncated transcript.jsonl + transcript_full.jsonl.
        root = self.root / 'ledger-full'
        root.mkdir()
        task = self.ledger_task(root, original_launch_request={'prompt': long_prompt},
                                turn_launch_request={'prompt': long_prompt})
        self.assertEqual(self.observed(root, task)['observed'], {'model': 'gemini-4-hydrogen-high', 'effort': 'high'})
        # Refusal: full transcript content disagrees with compact prefix/suffix.
        bad_rows = [dict(full_rows[0], content='<USER_REQUEST>\nDIFFERENT\n</USER_REQUEST>'), full_rows[1]]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in bad_rows))
        with self.assertRaisesRegex(ValueError, 'does not match compact transcript'):
            agy.native_identity(self.transcript, self.metadata, self.cwd, 'DIFFERENT', 'DIFFERENT', SINCE)
        # Refusal: full transcript metadata (created_at / step_index) disagrees with compact row.
        bad_meta = [dict(full_rows[0], created_at='2026-11-29T06:09:00Z'), full_rows[1]]
        full_path.write_text(''.join(json.dumps(r) + '\n' for r in bad_meta))
        with self.assertRaisesRegex(ValueError, 'row mismatch'):
            agy.native_identity(self.transcript, self.metadata, self.cwd, long_prompt, long_prompt, SINCE)
        # Refusal: symlinked transcript_full.jsonl is refused via O_NOFOLLOW.
        other = self.root / 'outside_full.jsonl'
        other.write_text(''.join(json.dumps(r) + '\n' for r in full_rows))
        full_path.unlink()
        full_path.symlink_to(other)
        with self.assertRaises(OSError):
            agy.native_identity(self.transcript, self.metadata, self.cwd, long_prompt, long_prompt, SINCE)

if __name__ == '__main__':
    unittest.main()
