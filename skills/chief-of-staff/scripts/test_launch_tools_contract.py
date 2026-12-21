"""Keep references/{dispatch,profiles}.md and tasks.validate_launch_options in step on the Claude worker launch suffix."""
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tasks

REFS = Path(__file__).resolve().parents[1] / 'references'
# The setup source of the worker floors (cookbooks/claude-code/files/worker-floor); absent in a deployed copy.
FLOOR_SOURCE = Path(__file__).resolve().parents[3] / 'worker-floor'
TOOL_DOCS = (REFS / 'dispatch.md', REFS / 'profiles.md')
BASE = 'Bash,Read,Edit,Write,Skill,ToolSearch'
LEGACY = BASE + ',Agent,AskUserQuestion'
# `--tools <list>` in backticks, optionally followed by "plus `,<Tool>`" naming an extra tool.
TOOLS_RE = re.compile(r'--tools ([A-Za-z]+(?:,[A-Za-z]+)*)`(?:,? \(?plus `,([A-Za-z]+)`)?')


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


def documented_tools(text):
    """Every --tools value documented for implementation workers, extras expanded."""
    values = set()
    for match in TOOLS_RE.finditer(text):
        values.add(match.group(1))
        if match.group(2):
            values.add(match.group(1) + ',' + match.group(2))
    return values


class LaunchToolsContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        source = self.root / 'brief.txt'
        source.write_text('owner brief fixture')
        receipt = self.root / 'request.json'
        receipt.write_text(json.dumps({
            'schema': 'owner-request-v1', 'controller_owner': 'controller', 'request_key': 'request-1',
            'action_id': 'action-1', 'source_kind': 'controller-brief', 'source_path': str(source),
            'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(), 'source_locator': 'whole-file'}))
        args = tasks.parser().parse_args([
            'new', '--owner', 'controller', '--topic', 'fixture', '--cwd', str(self.root), '--scope', 'fixture',
            '--acceptance', 'check', '--linear-waiver', 'fixture', '--quota-policy', 'auto-v1',
            '--owner-request-ref', str(receipt), '--action-id', 'action-1', '--workspace-mode', 'no_repository'])
        self.task = tasks.run(args, self.root)['task']
        self.home = self.root / 'floor-home'
        self.floor = self.home / '.claude/worker-floor'
        source_dir = self.home / 'Projects/setup/cookbooks/claude-code/files/worker-floor'
        for directory in (self.floor, source_dir):
            directory.mkdir(parents=True)
            for name in ('docs.json', 'impl.json'):
                (directory / name).write_text('{"permissions": {"deny": ["Bash(rm -rf *)"]}}\n')
                (directory / name).chmod(0o600)

    def validate(self, options, harness='claude'):
        with patch.object(tasks.Path, 'home', return_value=self.home):
            return tasks.validate_launch_options(self.root, self.task, harness, options)

    def impl(self, tools):
        return ['--settings', str(self.floor / 'impl.json'), '--tools', tools]

    def test_dispatch_md_documents_both_implementation_tool_lists(self):
        for doc in TOOL_DOCS:
            with self.subTest(doc=doc.name):
                found = documented_tools(doc.read_text())
                self.assertIn(BASE, found)
                self.assertIn(BASE + ',Agent', found)

    def test_every_documented_tools_value_is_accepted(self):
        for doc in TOOL_DOCS:
            for tools in sorted(documented_tools(doc.read_text())):
                with self.subTest(doc=doc.name, tools=tools):
                    self.assertNotIn('AskUserQuestion', tools)
                    self.validate(self.impl(tools))

    def test_accepts_exactly_the_four_approved_suffixes(self):
        self.validate(['--settings', str(self.floor / 'docs.json')])
        for tools in (BASE, BASE + ',Agent', LEGACY):
            with self.subTest(tools=tools):
                self.validate(self.impl(tools))

    def test_rejects_every_other_suffix(self):
        rejected = [
            self.impl(BASE + ',AskUserQuestion'), self.impl(BASE + ',WebFetch'), self.impl(BASE + ',Agent,WebFetch'),
            self.impl('Bash,Read,Edit,Write,Skill'), self.impl('Agent,' + BASE), self.impl(BASE + ',Agent,'),
            self.impl(''), self.impl(BASE.lower()),
            ['--settings', str(self.floor / 'impl.json')], ['--settings', str(self.floor / 'impl.json'), '--tools'],
            ['--settings', str(self.floor / 'docs.json'), '--tools', BASE],
            ['--tools', BASE, '--settings', str(self.floor / 'impl.json')],
            ['--settings', str(self.floor / 'impl.json'), '--tools', BASE, '--tools', BASE + ',Agent'],
            ['--settings=' + str(self.floor / 'impl.json'), '--tools', BASE],
            ['--settings', str(self.root / 'arbitrary.json'), '--tools', BASE],
            ['--tools', BASE], ['--dangerously-skip-permissions'],
        ]
        for options in rejected:
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'not an approved worker floor'):
                self.validate(options)
        for harness in ('codex', 'agy'):
            with self.subTest(harness=harness), self.assertRaisesRegex(ValueError, 'must be empty'):
                self.validate(self.impl(BASE), harness)


class WorkerFloorDenyTest(unittest.TestCase):
    """Workers push a branch; only the controller opens a pull request (pr_gate.py open)."""

    @unittest.skipUnless(FLOOR_SOURCE.is_dir(), 'runs in the setup checkout, where the floor source lives')
    def test_floors_deny_opening_a_pull_request_in_every_merge_spelling(self):
        for name in ('impl.json', 'docs.json'):
            deny = json.loads((FLOOR_SOURCE / name).read_text())['permissions']['deny']
            merge = [rule for rule in deny if 'pr merge' in rule]
            with self.subTest(floor=name):
                self.assertEqual(merge, ['Bash(gh pr merge:*)', 'Bash(gh -R * pr merge*)',
                                         'Bash(gh --repo * pr merge*)', 'Bash(gh --repo=* pr merge*)'])
                for verb in ('create', 'ready', 'reopen'):
                    self.assertEqual([rule for rule in deny if 'pr ' + verb in rule],
                                     [rule.replace('pr merge', 'pr ' + verb) for rule in merge], verb)


if __name__ == '__main__':
    unittest.main()
