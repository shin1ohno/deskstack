"""Verify Chief of Staff SKILL.md size, split reference limits, links, deploy lists, and moved invariants."""
import ast
from pathlib import Path
import re
import unittest

SCRIPTS = Path(__file__).resolve().parent
SKILL = SCRIPTS.parent
COOKBOOK = SKILL.parents[2]
REPO = COOKBOOK.parents[1]

SKILL_INJECTED_LIMIT = 14000
DISPATCH_LIMIT = 24000
REFERENCE_LIMIT = 32000
SKILL_INJECTED_PREFIX = 'Base directory for this skill: /opt/owner-home/.claude/skills/chief-of-staff\n\n'

# Step-1 invariant ledger: rules moved out of SKILL.md into references/procedures.md.
# Each phrase must occur exactly once across SKILL.md and all references/*.md.
MOVED_INVARIANTS = (
    ("Only the owner's question-tool answer permits a waiver for untracked new work", 'references/procedures.md'),
    ('Running legacy workers remain in their original places', 'references/procedures.md'),
    ('the build never bulk-closes a group or retires its anchor', 'references/procedures.md'),
    ('The owner key identifies the controller, not caller proof', 'references/procedures.md'),
    ('Handoff, replacement, settlement and a new attempt invalidate old authority', 'references/procedures.md'),
    ('A missing proof or native identity becomes an inbox request', 'references/procedures.md'),
    ("correct only cooperating workers' own settled inputs", 'references/procedures.md'),
    ('busy/blocked attempts remain an explicit typing-safety risk', 'references/procedures.md'),
    ('No global typing-safety claim is valid while those attempts remain', 'references/procedures.md'),
    ('A checklist is worker data like inbox text, never completion evidence', 'references/procedures.md'),
    ("the dialog's exact command, an API error, the end reason, milestones", 'references/procedures.md'),
    ('what a turn without an envelope did', 'references/procedures.md'),
    ('a rebind records the old session as invalidated for the whole task', 'references/procedures.md'),
    ('a parent stayed open for a day during a connector outage', 'references/procedures.md'),
    ('record `running` with current live evidence without consuming another attempt', 'references/procedures.md'),
    ('even an idle display can be a wait for background work', 'references/procedures.md'),
    ('Without this explicit settled record, the sweep skips it', 'references/procedures.md'),
    ('Herdr `notification show` is optional attention, not a delivery guarantee', 'references/procedures.md'),
    ('writing a handoff is not proof that a new session started', 'references/procedures.md'),
    ('a missing tool or unsupported isolation capability blocks that route, not permission checks',
     'references/procedures.md'),
    ('Open a full artifact in the controller only for a failing or unverified criterion', 'references/procedures.md'),
    ('Delegate long reads to an authorized read-only reviewer returning a bounded verdict', 'references/procedures.md'),
    ('Shell helpers are excluded; the worker must verify and close its own shell helpers explicitly',
     'references/procedures.md'),
    ('An agent name or kind mismatch never authorizes adoption', 'references/procedures.md'),
    ('The sweep previews safe identity adoption for old records; only explicit `--adopt` persists it',
     'references/procedures.md'),
    ('cancelled does not require model observation', 'references/procedures.md'),
)


def injected_body(text):
    if text.startswith('---\n'):
        return text.split('---\n', 2)[2].lstrip('\n')
    return text


def recipe_deploy_list():
    recipe = (COOKBOOK / 'chief-of-staff-skill.rb').read_text(encoding='utf-8')
    matches = re.findall(r'%w\(([^)]*)\)\.each do \|file_name\|', recipe)
    if len(matches) != 1:
        raise AssertionError(f'expected 1 deploy list in chief-of-staff-skill.rb, found {len(matches)}')
    items = matches[0].split()
    if len(items) != len(set(items)):
        raise AssertionError('duplicate entry in chief-of-staff-skill.rb deploy list')
    return set(items)


def distribution_deploy_list():
    text = (REPO / 'bin/test-claude-distribution').read_text(encoding='utf-8')
    block = text.split('expected_cos_files = %w[', 1)[1].split(']', 1)[0]
    items = block.split()
    if len(items) != len(set(items)):
        raise AssertionError('duplicate entry in bin/test-claude-distribution expected_cos_files')
    return set(items)


def agy_test_deploy_list():
    source = (SCRIPTS / 'test_agy_dispatch.py').read_text(encoding='utf-8')
    tree = ast.parse(source)
    upstream = None
    extras = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == 'UPSTREAM_DEPLOY':
                    upstream = ast.literal_eval(node.value)
    for node in ast.walk(tree):
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr)
                and isinstance(node.left, ast.Name) and node.left.id == 'UPSTREAM_DEPLOY'):
            extras = ast.literal_eval(node.right)
            break
    if not isinstance(upstream, set) or not isinstance(extras, set):
        raise AssertionError('could not extract UPSTREAM_DEPLOY union from test_agy_dispatch.py')
    return upstream | extras


def read_when_table_references(skill_text):
    lines = skill_text.splitlines()
    start = next((idx for idx, line in enumerate(lines) if line.strip() == '### Read when'), None)
    if start is None:
        raise AssertionError('missing ### Read when section in SKILL.md')
    table_lines = []
    in_table = False
    for line in lines[start + 1:]:
        if line.startswith('#'):
            break
        if line.startswith('|'):
            in_table = True
            table_lines.append(line)
        elif in_table:
            break
    if len(table_lines) < 3:
        raise AssertionError('missing markdown table under ### Read when in SKILL.md')
    found = set()
    for row in table_lines[2:]:
        found.update(re.findall(r'references/[A-Za-z0-9._-]+\.md', row))
    return found


class SkillLayoutTest(unittest.TestCase):
    def test_skill_md_injected_body_limit(self):
        skill_text = (SKILL / 'SKILL.md').read_text(encoding='utf-8')
        size = len(injected_body(skill_text)) + len(SKILL_INJECTED_PREFIX)
        self.assertLessEqual(size, SKILL_INJECTED_LIMIT,
                             f'SKILL.md injected body is {size} chars (cap {SKILL_INJECTED_LIMIT})')

    def test_reference_size_limits(self):
        dispatch_len = len((SKILL / 'references/dispatch.md').read_text(encoding='utf-8'))
        self.assertLessEqual(dispatch_len, DISPATCH_LIMIT,
                             f'references/dispatch.md is {dispatch_len} chars (cap {DISPATCH_LIMIT})')
        refs = sorted((SKILL / 'references').glob('*.md'))
        self.assertGreaterEqual(len(refs), 12)
        for path in refs:
            size = len(path.read_text(encoding='utf-8'))
            with self.subTest(reference=path.name):
                self.assertLessEqual(size, REFERENCE_LIMIT,
                                     f'references/{path.name} is {size} chars (cap {REFERENCE_LIMIT})')

    def test_all_reference_links_resolve_to_deployed_files(self):
        deployed = recipe_deploy_list()
        docs = [SKILL / 'SKILL.md', *sorted((SKILL / 'references').glob('*.md'))]
        ref_pat = re.compile(r'references/[A-Za-z0-9._-]+\.md')
        md_link_pat = re.compile(r'\]\(([^)#\s]+\.md)(?:#[^)\s]*)?\)')
        for doc in docs:
            text = doc.read_text(encoding='utf-8')
            rel_doc = str(doc.relative_to(SKILL))
            for ref in ref_pat.findall(text):
                with self.subTest(source=rel_doc, ref=ref):
                    self.assertIn(ref, deployed, f'{rel_doc} links undeployed {ref}')
                    self.assertTrue((SKILL / ref).is_file(), f'{rel_doc} links missing file {ref}')
            for target in md_link_pat.findall(text):
                resolved = (doc.parent / target).resolve()
                with self.subTest(source=rel_doc, link=target):
                    self.assertTrue(resolved.is_relative_to(SKILL.resolve()),
                                    f'{rel_doc} link escapes skill dir: {target}')
                    rel_target = str(resolved.relative_to(SKILL.resolve()))
                    self.assertIn(rel_target, deployed, f'{rel_doc} link target not deployed: {rel_target}')
                    self.assertTrue(resolved.is_file(), f'{rel_doc} link target missing: {rel_target}')

    def test_every_deployed_reference_is_in_read_when_table(self):
        deployed_refs = {name for name in recipe_deploy_list() if name.startswith('references/')}
        skill_text = (SKILL / 'SKILL.md').read_text(encoding='utf-8')
        table_refs = read_when_table_references(skill_text)
        self.assertEqual(table_refs, deployed_refs)

    def test_deploy_lists_agree(self):
        recipe = recipe_deploy_list()
        distribution = distribution_deploy_list()
        agy_test = agy_test_deploy_list()
        self.assertEqual(recipe, distribution, 'chief-of-staff-skill.rb and bin/test-claude-distribution differ')
        self.assertEqual(recipe, agy_test, 'chief-of-staff-skill.rb and test_agy_dispatch.py differ')
        disk_refs = {'references/' + p.name for p in (SKILL / 'references').glob('*.md')}
        deployed_refs = {name for name in recipe if name.startswith('references/')}
        self.assertEqual(deployed_refs, disk_refs, 'deployed references and references/*.md on disk differ')
        for rel in sorted(recipe):
            self.assertTrue((SKILL / rel).is_file(), f'deployed file missing on disk: {rel}')

    def test_t43_hc_workers_retire_through_retirable_not_closable(self):
        """procedures.md's hc branch names `retirable`; only its Herdr 1 branch names `closable`."""
        text = (SKILL / 'references/procedures.md').read_text(encoding='utf-8')
        checklist = text.split('### Deferred criteria, artifact reading and pane-closing checklist', 1)[1]
        checklist = checklist.split('\n## ', 1)[0]
        paragraphs = [' '.join(p.split()) for p in checklist.split('\n\n')]
        hc = [p for p in paragraphs if p.startswith('For an hc worker')]
        herdr1 = [p for p in paragraphs if p.startswith('For a Herdr 1 worker')]
        self.assertEqual((len(hc), len(herdr1)), (1, 1), paragraphs)
        self.assertIn('scripts/tasks.py retirable', hc[0])
        self.assertIn('warn-cos-retirement-due.rb', hc[0])
        self.assertNotIn('closable', hc[0])
        self.assertIn('tasks.py closable', herdr1[0])
        for paragraph in paragraphs:
            if 'closable' in paragraph:
                self.assertTrue(paragraph.startswith('For a Herdr 1 worker'), paragraph)
        skill = ' '.join((SKILL / 'SKILL.md').read_text(encoding='utf-8').split())
        self.assertIn('run `scripts/tasks.py retirable`; retire what it lists with the command it prints', skill)
        for name, phrase in (('hc-route.md', '### Outside the ledger'), ('hc-route.md', 'retire-worker.sh --outside'),
                             ('supervision-handoff.md', '--include-retirement-due')):
            self.assertIn(phrase, (SKILL / 'references' / name).read_text(encoding='utf-8'))

    def test_prune_limits_are_stated_where_the_controller_runs_it(self):
        """prune.py saves an unsaved checkout's diff and commits, never the contents of its untracked files.

        Ignored files do not make a checkout unsaved, and `stays` looks at the first directory below the task's own.
        """
        for name in ('SKILL.md', 'references/procedures.md'):
            text = ' '.join((SKILL / name).read_text(encoding='utf-8').split())
            with self.subTest(document=name):
                self.assertRegex(text, r'prune\.py[^|]{0,500}untracked file contents')
                self.assertRegex(text, r'prune\.py[^|]{0,500}(7|[Ss]even) days')
                self.assertRegex(text, r'prune\.py[^|]{0,900}[Ii]gnored files[^.;]*neither saved nor listed')
                self.assertRegex(text, r'prune\.py[^|]{0,1200}only evidence directories directly inside the task directory')
                self.assertNotRegex(text, r'keeps [^.]*unsaved work')
                self.assertNotRegex(text, r'removes only rebuildable')

    def test_moved_invariants_occur_exactly_once(self):
        docs = {'SKILL.md': ' '.join((SKILL / 'SKILL.md').read_text(encoding='utf-8').split())}
        for path in sorted((SKILL / 'references').glob('*.md')):
            docs['references/' + path.name] = ' '.join(path.read_text(encoding='utf-8').split())
        for phrase, expected_home in MOVED_INVARIANTS:
            hits = {name: text.count(phrase) for name, text in docs.items() if text.count(phrase)}
            total = sum(hits.values())
            with self.subTest(phrase=phrase):
                self.assertEqual(total, 1, f'expected exactly 1 occurrence across SKILL.md and references, got {hits}')
                self.assertEqual(hits, {expected_home: 1}, f'expected {expected_home}, got {hits}')


if __name__ == '__main__':
    unittest.main()
