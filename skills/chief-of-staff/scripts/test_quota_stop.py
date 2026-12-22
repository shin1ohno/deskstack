"""A recorded quota stop is usable (PR 1: tests T1-T5).

T1-T5 run in the hc fixture world of test_worker_placement. Only the tests defined in
QuotaStopTest run here; load_tests keeps the imported PlacementTest suite out.
"""
import copy
import hashlib
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
import unittest
import uuid
from unittest.mock import patch

import tasks
import test_worker_placement

CLAUDE_REMAINDER = 'authorize_claude_remainder'


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class QuotaStopTest(test_worker_placement.PlacementTest):

    def worker_floor(self):
        """S1: the deployed worker floor beside its setup source; returns the plan's suffix."""
        for directory in (self.home / '.claude/worker-floor',
                          self.home / 'Projects/setup/cookbooks/claude-code/files/worker-floor'):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / 'impl.json').write_text('{}\n')
            (directory / 'impl.json').chmod(0o644)
        return ['--settings', str(self.home / '.claude/worker-floor/impl.json'),
                '--tools', 'Bash,Read,Edit,Write,Skill,ToolSearch']

    def cli(self, *argv):
        return tasks.run(tasks.parser().parse_args([str(item) for item in argv]), self.root)

    def must(self, *argv):
        try:
            return self.cli(*argv)
        except (ValueError, OSError, KeyError, TypeError) as error:
            self.fail(str(argv[0]) + ' was refused: ' + str(error))

    @staticmethod
    def remove_tab_of(world, pane):
        import placement
        for space in world.doc['spaces']:
            space['tabs'] = [tab for tab in space['tabs']
                             if pane not in [address for _, address in placement.leaves(tab['root'])]]

    @staticmethod
    def put_tab(world, tab_id, pane, space=0):
        world.doc['spaces'][space]['tabs'].append(dict(id=tab_id, name='placed', root=dict(id=tab_id, type='row',
            children=[dict(id='leaf-' + pane, type='block', content=dict(terminal=pane))])))

    def stopped_hc_agy(self, observe=True):
        """An hc agy worker whose terminal finished and whose process ended."""
        world, task, launch, opened, transcript, process = self._hc_agy_started()
        if observe:
            self.must('observe', task, '--owner', self.owner, '--transcript', transcript,
                      '--launch-prompt', 'hc agy fixture')
        world.terminals[opened['pane']]['state'] = 'finished'
        process.terminate()
        process.wait()
        return world, task, opened, transcript

    def settle(self, task, *extra):
        if tasks.read_task(self.root, task)['state'] != 'needs-user':
            self.must('update', task, '--owner', self.owner, '--state', 'needs-user',
                      '--note', 'agy stopped on credits')
        return self.must('settle', task, '--owner', self.owner, '--note', 'agy stopped on credits',
                         '--evidence', 'hc finished and empty process group', *extra)['task']

    def show_screen(self, screen):
        import placement
        before = placement.native
        def native(argv, **kwargs):
            if argv[:3] == ['hc', 'read', '--json']:
                return json.dumps({'complete': True, 'how': 'screen', 'text': screen}, ensure_ascii=False)
            return before(argv, **kwargs)
        patcher = patch.object(placement, 'native', native)
        patcher.start()
        self.addCleanup(patcher.stop)

    def interrupt_args(self, task, captured, session=None):
        """quota-interrupt arguments; the session is set on the namespace so the base parser can run them."""
        args = tasks.parser().parse_args(['quota-interrupt', task, '--owner', self.owner,
            '--screen-ref', captured['path'], '--screen-sha256', captured['sha256'],
            '--remainder', 'finish the path table'])
        args.session_id = session
        return args

    def agy_session(self, task, prompt, created_at):
        """Write another agy session in the fixture's native root, listed in its metadata cache."""
        session = str(uuid.uuid4())
        native_root = self.home / '.gemini' / 'antigravity-cli'
        transcript = native_root / 'brain' / session / '.system_generated' / 'logs' / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
            'created_at': created_at, 'content': '<USER_REQUEST>\n' + prompt + '\n</USER_REQUEST>'}) + '\n')
        metadata = native_root / 'cache' / 'conversation_metadata.json'
        cache = json.loads(metadata.read_text())
        cache['conversations'][session] = {'summary': {'ID': session, 'WorkspaceURIs': [self.repo.resolve().as_uri()]}}
        metadata.write_text(json.dumps(cache))
        return session

    # T1: a finished hc terminal without a layout tab is a proven stop.
    def test_t1_finished_hc_agy_without_tab_settles(self):
        import placement
        world, task, opened, _transcript = self.stopped_hc_agy()
        self.remove_tab_of(world, opened['pane'])
        settled = self.settle(task)
        self.assertTrue(placement.verify_lineage_settled(self.root, settled))
        settlement = settled['history'][-1]['settlement']
        self.assertEqual((settlement['attempt'], settlement['evidence_class']),
                         (1, placement.SETTLEMENT_EVIDENCE_CLASS))

    # T2: everything else that proves the worker ended still refuses.
    def test_t2_stop_proof_refuses_reused_tab_move_live_terminal_and_busy_group(self):
        import placement
        world, task, opened, _transcript = self.stopped_hc_agy()
        self.remove_tab_of(world, opened['pane'])
        saved = self.settle(task)
        attempt, pane = saved['attempts'][-1], opened['pane']
        terminal = copy.deepcopy(world.terminals[pane])
        stranger = 't' + uuid.uuid4().hex[:6]
        busy = patch.object(placement, 'process_group_is_empty', return_value=False)
        cases = [
            ('tab id reused', lambda: self.put_tab(world, attempt['placement']['tab_id'], stranger),
             'tab now holds another terminal'),
            ('tab moved', lambda: self.put_tab(world, 'elsewhere', pane), 'was moved'),
            ('terminal live', lambda: world.terminals[pane].update(state='live'), 'has not finished'),
            ('terminal replaced', lambda: world.terminals[pane].update(created_ms=1), 'native identity'),
            ('process group not empty', busy.start, 'process group still has live'),
        ]
        for name, change, message in cases:
            change()
            try:
                with self.assertRaisesRegex(ValueError, message, msg=name):
                    placement.verify_stopped_attempt(self.root, saved, attempt)
            finally:
                if name == 'process group not empty':
                    busy.stop()
                self.remove_tab_of(world, pane)
                self.remove_tab_of(world, stranger)
                world.terminals[pane] = copy.deepcopy(terminal)
            self.assertTrue(placement.same_stopped_proof(
                placement.verify_stopped_attempt(self.root, saved, attempt),
                saved['history'][-1]['settlement']['native_end']), name)

    # T3: a worker that stopped in its first turn binds its session only through its own transcript.
    def test_t3_never_observed_agy_binds_session_from_its_own_transcript(self):
        world, task, opened, transcript = self.stopped_hc_agy(observe=False)
        session = transcript.parent.parent.parent.name
        self.must('update', task, '--owner', self.owner, '--state', 'needs-user', '--note', 'agy stopped on credits')
        self.show_screen(self.AGY_CREDIT_SCREEN)
        captured = self.must('interruption-inspect', task, '--owner', self.owner)['inspection']
        try:
            episode = tasks.run(self.interrupt_args(task, captured, session), self.root)['quota_episode']
        except ValueError as error:
            self.fail('a never-observed agy stop with its own session was refused: ' + str(error))
        self.assertEqual((episode['harness'], episode['native_session']), ('agy', session))
        saved = tasks.read_task(self.root, task)
        self.assertEqual(saved['attempts'][-1]['native_session'], session)
        self.assertEqual(saved['attempts'][-1]['identity_verified']['session'], session)
        # The parser takes the candidate too.
        self.assertEqual(tasks.parser().parse_args(['quota-interrupt', task, '--screen-ref', '/x', '--remainder', 'r',
                                                    '--session-id', session]).session_id, session)
        # A later settlement keeps the bound session, so the episode's lineage digest still holds.
        with self.assertRaisesRegex(ValueError, 'differs from the bound native session'):
            self.cli('settle', task, '--owner', self.owner, '--note', 'n', '--evidence', 'e',
                     '--session-id', str(uuid.uuid4()))
        settled = self.settle(task)
        self.assertEqual(settled['history'][-1]['settlement']['native_session'], session)
        self.assertEqual(tasks.lineage_snapshot(self.root, settled)['digest'], episode['lineage_digest'])

    def test_t3_forged_or_mismatched_agy_session_is_refused(self):
        world, task, opened, transcript = self.stopped_hc_agy(observe=False)
        own = transcript.parent.parent.parent.name
        self.must('update', task, '--owner', self.owner, '--state', 'needs-user', '--note', 'agy stopped on credits')
        self.show_screen(self.AGY_CREDIT_SCREEN)
        created = tasks.read_task(self.root, task)['attempts'][-1]['created_at']
        early = (datetime.fromisoformat(created.replace('Z', '+00:00')) - timedelta(hours=1)).isoformat()
        cases = [
            ('no candidate', None, 'binding or front-controller proof is invalid'),
            ('malformed UUID', own.upper(), 'canonical native session'),
            ('UUID without a transcript', str(uuid.uuid4()), 'native session evidence is unavailable'),
            ('another prompt', self.agy_session(task, 'another task prompt', created), 'original native request mismatch'),
            ('before the reservation', self.agy_session(task, 'hc agy fixture', early), 'predates reservation'),
        ]
        for name, session, message in cases:
            captured = self.must('interruption-inspect', task, '--owner', self.owner)['inspection']
            with self.assertRaisesRegex(ValueError, message, msg=name):
                tasks.run(self.interrupt_args(task, captured, session), self.root)
            saved = tasks.read_task(self.root, task)
            self.assertIsNone(saved.get('quota_episode'), name)
            self.assertIsNone(saved['attempts'][-1].get('native_session'), name)
        captured = self.must('interruption-inspect', task, '--owner', self.owner)['inspection']
        tasks.run(self.interrupt_args(task, captured, own), self.root)
        # A Codex attempt never takes an agy candidate.
        saved = tasks.read_task(self.root, task)
        codex = copy.deepcopy(saved)
        codex['quota_episode'] = None
        codex['attempts'][-1]['kind'] = 'codex'
        codex['attempts'][-1].pop('native_session')
        tasks.save_task(self.root, codex)
        with self.assertRaisesRegex(ValueError, 'requires an agy attempt'):
            tasks.run(self.interrupt_args(task, captured, own), self.root)
        # A bound session cannot be swapped for another candidate.
        tasks.save_task(self.root, dict(saved, quota_episode=None))
        with self.assertRaisesRegex(ValueError, 'differs from the bound native session'):
            tasks.run(self.interrupt_args(task, captured, str(uuid.uuid4())), self.root)

    def granted_claude_remainder(self):
        """S4-4 shape: settled agy credit stop, owner grant for the Claude remainder."""
        task, opened, _reads = self._finished_hc_agy(self.AGY_CREDIT_SCREEN)
        _captured, episode = self._interrupt_from_inspection(task)
        resolved = self._resolve_claude_remainder(task, episode, opened['terminal_id'])
        self.assertEqual(resolved['quota_episode']['owner_grant']['resolution'], CLAUDE_REMAINDER)
        return resolved

    def select_claude(self, task):
        """Register a real quota selection for the Claude cell of the same row."""
        import placement
        saved = tasks.read_task(self.root, task)
        fixture_bin = self.home / 'bin'
        if not (fixture_bin / 'claude').exists():
            (fixture_bin / 'claude').symlink_to(test_worker_placement.NATIVE)
        setup = self.managed / 'setup'
        sources = setup / 'cookbooks/claude-code/files/instructions/generated'
        sources.mkdir(parents=True, exist_ok=True)
        (sources / 'common.claude.md').write_text('common fixture')
        (sources / 'dev.claude.md').write_text('dev fixture')
        subprocess.run(['git', 'init', '-q', str(setup)], check=True)
        profile = self.home / '.agents/profiles/dev.claude.md'
        profile.parent.mkdir(parents=True, exist_ok=True)
        rendered = b'common fixture\ndev fixture'
        profile.write_bytes(rendered)
        directory = self.root / task
        plan_file = directory / 'claude-plan.json'
        native_session = str(uuid.uuid4())
        plan = {'harness': 'claude', 'profile': 'dev', 'route': 'hc', 'model': 'sonnet', 'effort': 'medium',
                'cwd': str(self.repo), 'launch_ready': True, 'task_id': task,
                'owner_epoch': placement.owner_epoch(saved), 'origin_receipt_sha256': saved['origin']['receipt_sha256'],
                'profile_file': str(profile), 'source_root': str(sources),
                'instruction_bytes': len(rendered), 'instruction_sha256': hashlib.sha256(rendered).hexdigest(),
                'native_session_id': native_session, 'claude_config_home': str(self.home / '.claude'),
                'argv': ['claude', '--model', 'sonnet', '--effort', 'medium', '--append-system-prompt-file',
                         str(profile), '--session-id', native_session],
                'worker_floor': self.worker_floor(),
                'env_set': {'CLAUDE_CODE_DISABLE_CLAUDE_MDS': '1'}, 'env_unset': ['CLAUDE_CODE_EFFORT_LEVEL']}
        plan_file.write_text(json.dumps(plan))
        request = json.loads((directory / 'selection.json').read_text())
        request.update(allowed_harnesses=['agy', 'claude'], plans=dict(request['plans'], claude={
            'path': str(plan_file), 'sha256': hashlib.sha256(plan_file.read_bytes()).hexdigest()}))
        path = directory / 'selection-2.json'
        path.write_text(json.dumps(request))
        self.must('quota', task, '--owner', self.owner, '--selection-file', path,
                  '--selection-sha256', hashlib.sha256(path.read_bytes()).hexdigest())
        return plan_file

    def reserve_claude(self, task, plan_file):
        return self.cli('attempt', task, '--owner', self.owner, '--kind', 'claude', '--model', 'sonnet',
                        '--effort', 'medium', '--profile', 'dev', '--route', 'hc', '--plan', plan_file,
                        '--reason', 'owner granted the Claude remainder')['task']

    # T4: the owner's Claude-remainder grant after a settled agy stop reserves Claude in the same task.
    def test_t4_granted_claude_remainder_is_reserved_in_the_same_task(self):
        import placement
        resolved = self.granted_claude_remainder()
        task = resolved['id']
        self.assertTrue(placement.verify_lineage_settled(self.root, resolved))
        plan_file = self.select_claude(task)
        try:
            reserved = self.reserve_claude(task, plan_file)
        except ValueError as error:
            self.fail('the granted Claude remainder was refused: ' + str(error))
        self.assertEqual(reserved['id'], task)
        self.assertEqual([(item['number'], item['kind']) for item in reserved['attempts']], [(1, 'agy'), (2, 'claude')])
        self.assertEqual(reserved['state'], 'starting')
        self.assertEqual(tasks.lineage_snapshot(self.root, reserved)['spent'], 2)

    # T5: the successor check binds the exact settled attempt and the owner grant.
    def test_t5_quota_successor_refuses_other_attempt_missing_settlement_and_legacy(self):
        import placement
        resolved = self.granted_claude_remainder()
        prior = resolved['attempts'][0]
        self.assertTrue(placement.verify_quota_successor(resolved, resolved, prior, 'claude'))
        def without_settlement(task):
            task['history'] = [entry for entry in task['history'] if not entry.get('settlement')]
        def other_settlement_class(task):
            next(entry for entry in reversed(task['history']) if entry.get('settlement'))['settlement'][
                'evidence_class'] = placement.LEGACY_SETTLEMENT_CLASS
        def other_settled_session(task):
            next(entry for entry in reversed(task['history']) if entry.get('settlement'))['settlement'][
                'native_session'] = str(uuid.uuid4())
        def settled_as_attempt_two(task):
            next(entry for entry in reversed(task['history']) if entry.get('settlement'))['settlement']['attempt'] = 2
        def episode(key, value):
            return lambda task: task['quota_episode'].update({key: value})
        def grant(key, value):
            return lambda task: task['quota_episode']['owner_grant'].update({key: value})
        cases = [
            ('another attempt number', settled_as_attempt_two, dict(prior, number=2), 'claude'),
            ('another nonce', lambda task: None, dict(prior, nonce='other-nonce'), 'claude'),
            ('another harness on record', lambda task: None, dict(prior, kind='codex'), 'claude'),
            ('episode of another task', episode('task', 'other-task'), prior, 'claude'),
            ('missing settlement', without_settlement, prior, 'claude'),
            ('legacy settlement class', other_settlement_class, prior, 'claude'),
            ('settled another session', other_settled_session, prior, 'claude'),
            ('legacy task', lambda task: task.update(quota_policy='legacy'), prior, 'claude'),
            ('active policy hold', lambda task: task.update(policy_hold={'state': 'active', 'harness': 'agy'}),
             prior, 'claude'),
            ('no owner grant', lambda task: task['quota_episode'].pop('owner_grant'), prior, 'claude'),
            ('grant for another generation', grant('episode_generation', 99), prior, 'claude'),
            ('grant for another lineage', grant('lineage_digest', 'f' * 64), prior, 'claude'),
            ('grant without a decision', grant('decision_sha256', None), prior, 'claude'),
            ('grant for another target', grant('target', 'codex'), prior, 'claude'),
            ('grant from another task', grant('task', 'other-task'), prior, 'claude'),
            ('Codex is not granted', lambda task: None, prior, 'codex'),
        ]
        for name, change, attempt, kind in cases:
            with self.subTest(case=name):
                task = copy.deepcopy(resolved)
                change(task)
                self.assertFalse(placement.verify_quota_successor(task, task, attempt, kind))
        # The archived episode still admits the same attempt; the attempt command refuses a forged settlement.
        archived = copy.deepcopy(resolved)
        archived['quota_episode_history'] = [archived.pop('quota_episode')]
        self.assertTrue(placement.verify_quota_successor(archived, archived, prior, 'claude'))
        plan_file = self.select_claude(resolved['id'])
        forged = tasks.read_task(self.root, resolved['id'])
        other_settled_session(forged)
        tasks.save_task(self.root, forged)
        with self.assertRaisesRegex(ValueError, 'legacy reroute requires settled native quota'):
            self.reserve_claude(resolved['id'], plan_file)
        self.assertEqual(len(tasks.read_task(self.root, resolved['id'])['attempts']), 1)


def load_tests(loader, standard_tests, pattern):
    suite = unittest.TestSuite()
    for name in loader.getTestCaseNames(QuotaStopTest):
        if name in QuotaStopTest.__dict__:
            suite.addTest(QuotaStopTest(name))
    return suite


if __name__ == '__main__':
    unittest.main()
