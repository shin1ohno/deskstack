"""Exercise quota display against native-shaped ledger data."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_board import BOARD, Fixture, RUBY


class QuotaBoardTest(unittest.TestCase):
    def test_board_worker_text_is_not_quota_or_completion_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'state'
            fixture = Fixture(root)
            fixture.task(1, 'quota', 'needs-user', kind='agy',
                quota_selection={'context': {'row': {'default': 'codex'}},
                    'decision': {'outcome': {'selected': 'agy', 'launch_basis': 'preferred_unknown', 'skipped': ['codex']}},
                    'signals': {'codex': {'status': 'exhausted', 'reason': '<script>quota</script>', 'reset': 1900000000}},
                    'source': {'path': '/evidence/selection.json'}},
                quota_episode={'harness': 'agy', 'state': 'post_start_owner_pending',
                    'reason': 'unverified', 'trigger_path': '/evidence/native',
                    'request_path': '/evidence/question', 'decisions': [{'choice': 'wait_same'}]},
                exclusion_audit=[{'status': 'audit_unverified'}])
            cmd = [RUBY, str(BOARD), '--no-gh', '--state-dir', str(root)]
            data = json.loads(subprocess.run(cmd + ['--dump-json'], check=True, capture_output=True, text=True).stdout)
            row = data['needs_you'][0]
            facts = {fact['label']: fact['value'] for fact in row['facts']}
            self.assertIn('codex → agy', facts.get('Quota selection', ''))
            self.assertEqual(facts.get('Quota skips'), 'codex')
            self.assertIn('<script>quota</script>', facts.get('Quota codex', ''))
            self.assertIn('/evidence/native', facts.get('Quota interruption', ''))
            self.assertIn('decision wait_same', facts.get('Quota interruption', ''))
            self.assertEqual(facts.get('Exclusion audit'), 'audit_unverified')
            self.assertEqual(facts.get('Status'), 'no Claude state file (agy worker)')
            self.assertNotEqual(row['state'], 'accepted')
            html = Path(directory) / 'board.html'
            subprocess.run(cmd + ['--snapshot', str(html)], check=True, capture_output=True, text=True)
            output = html.read_text()
            self.assertNotIn('<script>quota</script>', output)
            self.assertIn('\\u003cscript\\u003equota', output)


if __name__ == '__main__':
    unittest.main()
