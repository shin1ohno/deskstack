"""agy credit exhaustion: recognition of agy's own stop text and the cross-task auto-v1 skip.

Fixture text is copied from the 2026-12-07 dispatch smoke (tasks 70305be2f68c47a2 and
6e6b5988318f4d3e): the hc status/screen line and the agy --log-file lines.
"""
import hashlib
import json
import socket
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import placement
import quota
import tasks

CREDIT_SCREEN = ('⚠ Your AI credits balance is too low to continue.\n'
                 'Error ID: f146d807-96b3-4c1c-a00b-aed167654b5d-301-2008\n')
LOG_LINE = ('E1208 01:24:55.697115    1154 errorreport.go:282] agent executor error: generating and executing: '
            'transport error (ResourceExhausted, HTTP 429): Resource has been exhausted (e.g. check quota).: '
            'RESOURCE_EXHAUSTED (code 429): Resource has been exhausted (e.g. check quota).')
LOGIN_LINE = ('E1208 01:24:49.942037     181 credits_manager.go:63] failed to refresh G1 credits: failed to get '
              'load code assist response: error getting token source: You are not logged into Antigravity.')
CREDIT = 'your ai credits balance is too low'
LOG_MATCH = 'resource_exhausted (code 429)'


class RecognitionTest(unittest.TestCase):
    def test_agy_credit_screen_is_recognized_only_for_agy(self):
        self.assertEqual(placement.interruption_screen_match('agy', CREDIT_SCREEN), CREDIT)
        self.assertIsNone(placement.interruption_screen_match('codex', CREDIT_SCREEN))
        self.assertEqual(placement.interruption_screen_match('codex', 'Rate limit reached; try again later.\n'),
                         'rate limit')

    def test_log_line_shape_is_exact(self):
        self.assertIsNotNone(placement.AGY_LOG_EXHAUSTION_LINE.fullmatch(LOG_LINE))
        self.assertIsNone(placement.AGY_LOG_EXHAUSTION_LINE.fullmatch(LOGIN_LINE))
        self.assertIsNone(placement.AGY_LOG_EXHAUSTION_LINE.fullmatch('I said RESOURCE_EXHAUSTED (code 429) once'))

    def test_refusals_stay_refusals(self):
        cases = {'unrecognized': 'Error: connection reset by peer\n',
                 'login prompt with credit text': 'Please sign in to continue.\n' + CREDIT_SCREEN,
                 'not logged in': 'You are not logged in.\n' + CREDIT_SCREEN,
                 'permission dialog with limit text': 'Rate limit reached\nDo you want to proceed?\n❯ 1. Yes\n  2. No\n',
                 'similar prose': 'Your AI credit balance looks fine.\n'}
        for name, text in cases.items():
            for harness in ('agy', 'codex'):
                with self.subTest(case=name, harness=harness):
                    self.assertIsNone(placement.interruption_screen_match(harness, text))

    def test_credit_text_is_never_a_policy_screen(self):
        self.assertIn(CREDIT, placement.LIMIT_SCREEN_TOKENS)

    def test_placement_and_quota_agree_on_agy_matches(self):
        self.assertEqual(set(placement.AGY_EXHAUSTION_MATCHES), set(quota.AGY_EXHAUSTION_MATCHES))


class CrossTaskSkipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.host = socket.gethostname()
        self.now = int(datetime.now(timezone.utc).timestamp())

    def other_task(self, task_id='a' * 16, *, owner='hc:default#t45', host=None, match=CREDIT, observed=None,
                   history=False, **episode_fields):
        directory = self.root / task_id
        directory.mkdir(exist_ok=True)
        trigger = directory / 'interruption-screen-fixture.txt'
        trigger.write_text(CREDIT_SCREEN + LOG_LINE + '\n')
        observed = self.now - 60 if observed is None else observed
        episode = {'state': 'question_delivery_pending', 'task': task_id, 'harness': 'agy', 'generation': 1,
                   'host': host or self.host, 'trigger_source': 'controller_screen', 'trigger_match': match,
                   'trigger_path': str(trigger), 'trigger_sha256': hashlib.sha256(trigger.read_bytes()).hexdigest(),
                   'observed_at': datetime.fromtimestamp(observed, timezone.utc).isoformat(), 'reset': None,
                   'quota_status': 'unknown', **episode_fields}
        task = {'id': task_id, 'owner': owner}
        if history:
            task['quota_episode_history'] = [episode]
        else:
            task['quota_episode'] = episode
        return task

    def signal(self, *items, owner='hc:default#t45', now=None):
        return quota.recorded_agy_exhaustion(list(items), owner, self.host, self.now if now is None else now)

    def test_recorded_credit_and_log_episodes_skip_agy_until_bounded_expiry(self):
        for match in (CREDIT, LOG_MATCH):
            with self.subTest(match=match):
                found = self.signal(self.other_task(match=match))
                self.assertEqual((found['status'], found['reason'], found['reset_basis']),
                                 ('exhausted', 'recorded_agy_quota_exhaustion', 'bounded_expiry'))
                self.assertEqual(found['reset'], self.now - 60 + quota.AGY_EXHAUSTION_SKIP_SECONDS)
                self.assertEqual(found['evidence']['task'], 'a' * 16)
        self.assertEqual(quota.AGY_EXHAUSTION_SKIP_SECONDS, 6 * 3600)
        self.assertIsNotNone(self.signal(self.other_task(history=True)))
        expired = self.other_task(observed=self.now - quota.AGY_EXHAUSTION_SKIP_SECONDS)
        self.assertIsNone(self.signal(expired))
        self.assertIsNotNone(self.signal(self.other_task(observed=self.now - quota.AGY_EXHAUSTION_SKIP_SECONDS + 1)))

    def test_skip_ends_on_reset_or_recorded_clearance(self):
        self.assertIsNone(self.signal(self.other_task(reset=self.now)))
        early = self.signal(self.other_task(reset=self.now + 30))
        self.assertEqual((early['reset'], early['reset_basis']), (self.now + 30, 'native_reset'))
        self.assertIsNone(self.signal(self.other_task(inspection_cleared=True)))
        self.assertIsNone(self.signal(self.other_task(state='completed')))
        # An owner stop or a Claude-remainder grant does not restore agy credits.
        self.assertIsNotNone(self.signal(self.other_task(state='cancelled')))
        self.assertIsNotNone(self.signal(self.other_task(state='claude_remainder_pending')))

    def test_only_same_owner_host_and_recognized_agy_evidence_counts(self):
        self.assertIsNone(self.signal(self.other_task(owner='hc:default#t99')))
        self.assertIsNone(self.signal(self.other_task(host='another-host')))
        self.assertIsNone(self.signal(self.other_task(match='rate limit')))
        self.assertIsNone(self.signal(self.other_task(match=None)))
        self.assertIsNone(self.signal(self.other_task(harness='codex')))
        self.assertIsNone(self.signal(self.other_task(trigger_source='fixed_rpc')))
        tampered = self.other_task()
        Path(tampered['quota_episode']['trigger_path']).write_text('Error: connection reset by peer\n')
        self.assertIsNone(self.signal(tampered))
        with self.assertRaisesRegex(ValueError, 'owner, host'):
            quota.recorded_agy_exhaustion([], '', self.host, self.now)


class SelectionSkipTest(unittest.TestCase):
    """Real tasks.selection_inputs with prepared plans; only plan identity checks are stubbed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        source = self.root / 'brief.txt'
        source.write_text('owner brief fixture')
        receipt = self.root / 'request.json'
        receipt.write_text(json.dumps({'schema': 'owner-request-v1', 'controller_owner': 'controller',
            'request_key': 'request-1', 'action_id': 'action-1', 'source_kind': 'controller-brief',
            'source_path': str(source), 'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'source_locator': 'whole-file'}))
        self.receipt = receipt
        self.executable = self.root / 'fake-native'
        self.executable.write_bytes(b'synthetic executable fixture')
        self.executable.chmod(0o700)

    def new_task(self, action):
        receipt = self.root / ('request-' + action + '.json')
        document = json.loads(self.receipt.read_text())
        document['action_id'] = action
        receipt.write_text(json.dumps(document))
        return tasks.run(tasks.parser().parse_args(['new', '--owner', 'controller', '--topic', 'fixture',
            '--cwd', str(self.root), '--scope', 'fixture', '--acceptance', 'check', '--linear-waiver', 'fixture',
            '--quota-policy', 'auto-v1', '--owner-request-ref', str(receipt), '--action-id', action,
            '--workspace-mode', 'no_repository']), self.root)['task']

    def record_exhaustion(self, task, observed, **fields):
        trigger = self.root / task['id'] / 'interruption-screen-fixture.txt'
        trigger.write_text(CREDIT_SCREEN)
        task['quota_episode'] = {'state': 'question_delivery_pending', 'task': task['id'], 'harness': 'agy',
            'generation': 1, 'host': socket.gethostname(), 'trigger_source': 'controller_screen',
            'trigger_match': CREDIT, 'trigger_path': str(trigger),
            'trigger_sha256': hashlib.sha256(trigger.read_bytes()).hexdigest(),
            'observed_at': datetime.fromtimestamp(observed, timezone.utc).isoformat(), 'reset': None,
            'quota_status': 'unknown', **fields}
        tasks.save_task(self.root, task)

    def select(self, task, at, allowed=('agy', 'claude')):
        directory = self.root / task['id']
        plans = {}
        cells = {'agy': ('gemini-4-hydrogen-medium', 'medium'), 'claude': ('haiku', 'medium')}
        for name in allowed:
            path = directory / ('plan-' + name + '.json')
            path.write_text(json.dumps({'harness': name, 'model': cells[name][0], 'effort': cells[name][1],
                                        'profile': 'dev', 'route': 'hc', 'native_executable': str(self.executable),
                                        'native_executable_stat': quota.executable_stat(self.executable)}))
            plans[name] = {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        document = {'schema': 'quota-selection-request-v1', 'task_id': task['id'],
            'owner_epoch': tasks.placement.owner_epoch(task), 'origin_receipt_sha256': task['origin']['receipt_sha256'],
            'work_type': 'Small edits, extraction', 'stage': None, 'review_author': None, 'failed_check': False,
            'long_work': False, 'base_models': None, 'profile': 'dev', 'route': 'hc',
            'allowed_harnesses': list(allowed), 'required_tools': [], 'plans': plans}
        with patch.object(tasks.placement, 'verify_claude_plan', return_value=True, create=True), \
             patch.object(tasks.agy, 'verify_frozen_plan', return_value=None), \
             patch.object(tasks.shutil, 'which', return_value=str(self.executable)):
            return tasks.selection_inputs(self.root, task, document, at)

    def test_other_task_exhaustion_skips_agy_and_offers_claude_as_unknown(self):
        at = int(datetime.now(timezone.utc).timestamp())
        before = self.select(self.new_task('action-b'), at)['decision']['outcome']
        self.assertEqual((before['selected'], before['launch_basis']), ('agy', 'preferred_unknown'))
        exhausted = self.new_task('action-a')
        self.record_exhaustion(exhausted, at - 120)
        current = tasks.read_task(self.root, [item['id'] for item in tasks.ledger_tasks(self.root)
                                              if item['id'] != exhausted['id']][0])
        selected = self.select(current, at)
        outcome = selected['decision']['outcome']
        self.assertEqual((outcome['status'], outcome['selected'], outcome['launch_basis'], outcome['skipped']),
                         ('selected', 'claude', 'preferred_unknown', ['agy']))
        self.assertEqual(selected['signals']['agy']['reason'], 'recorded_agy_quota_exhaustion')
        self.assertEqual(selected['signals']['agy']['evidence']['task'], exhausted['id'])
        self.assertEqual(selected['signals']['claude'], quota.unknown('no_verified_native_quota'))
        self.assertLessEqual(selected['decision']['expires_at'], at + 60)
        only_agy = self.select(current, at, allowed=('agy',))['decision']['outcome']
        self.assertEqual((only_agy['status'], only_agy['skipped']), ('needs_owner', ['agy']))
        later = at - 120 + quota.AGY_EXHAUSTION_SKIP_SECONDS
        expired = self.select(current, later)['decision']['outcome']
        self.assertEqual((expired['selected'], expired['skipped']), ('agy', []))
        self.record_exhaustion(exhausted, at - 120, inspection_cleared=True)
        cleared = self.select(current, at)['decision']['outcome']
        self.assertEqual((cleared['selected'], cleared['skipped']), ('agy', []))


if __name__ == '__main__':
    unittest.main()
