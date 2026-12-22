"""Worker placement names, the herdr-app document readback after worker-open, the read-only
visibility report and the republication of a missing space or tab (hc-route.md "Where a worker
is placed"). The receiving system is the fixture core of test_worker_placement: its document and
terminals are what Yebisu would read."""
import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import tasks
# The module, not its classes: a TestCase imported by name would run here a second time.
import test_worker_placement as base


class PlaceNamesTest(unittest.TestCase):
    # The fixture core (base.NativeWorld) and the helpers of the placement suite.
    setUp = base.PlacementTest.setUp
    world = base.PlacementTest.world
    task = base.PlacementTest.task
    open = base.PlacementTest.open
    creates = base.PlacementTest.creates
    helper_call = base.PlacementTest.helper_call

    # Fixture tasks -----------------------------------------------------------------------------

    def described(self, topic, kind=None, linear=None):
        """An hc task whose topic, kind and Linear child are as the controller recorded them."""
        task = self.task('hc')
        record = tasks.read_task(self.root, task)
        record.update(topic=topic, task_kind=kind)
        if linear:
            record['linear'] = dict(child=linear, parent='ABC-662', state=None, history=[])
        tasks.save_task(self.root, record)
        return task

    def owned_space(self, world, workspace_id):
        spaces = [s for s in world.doc['spaces'] if s['id'] == workspace_id]
        return spaces[0] if spaces else None

    def tab_names(self, world, workspace_id):
        return {tab['id']: tab['name'] for tab in self.owned_space(world, workspace_id)['tabs']}

    def doc_sets(self, world):
        return [c for c in world.calls if c[:2] == ['rpc', 'doc.set']]

    def report(self):
        return tasks.run(tasks.parser().parse_args(['group-reconcile', '--report', '--owner', self.owner,
                                                    '--hc-session', 'fixture']), self.root)

    def reconcile(self, member, evidence_text='controller saw the space missing in Yebisu'):
        evidence = self.root / member['task_id'] / 'republish-evidence.txt'
        evidence.write_text(evidence_text)
        return tasks.run(tasks.parser().parse_args(['group-reconcile', '--owner', self.owner, '--hc-session',
            'fixture', '--group-key', member['group_key'], '--generation', str(member['generation']),
            '--evidence', str(evidence)]), self.root)

    # (1) Names ---------------------------------------------------------------------------------

    def test_new_group_space_and_tab_names_for_build_review_plan_and_helper(self):
        import placement
        world = self.world('hc')
        world.terminals['t1']['title'] = 'CoS improvement'
        build = self.open(self.described(
            'Build: readable Workers space and tab names, doc readback and recovery (ABC-663)',
            'build', 'ABC-663'), 'hc')['placement']
        review = self.open(self.described('Review PR 1448 placement names and readback', 'review', 'ABC-664'),
                           'hc')['placement']
        plan_task = self.described('Plan: worker placement rule', 'plan', 'ABC-665')
        plan = self.open(plan_task, 'hc')['placement']
        helper = self.helper_call(plan_task, 'hc', credentials=False)
        self.assertIn('helper', helper, helper)
        helper = helper['helper']['placement']
        space = self.owned_space(world, build['workspace_id'])
        print('\nspace name:', space['name'])
        self.assertEqual(space['name'], 'Workers · CoS improvement')
        target = dict(route='hc', session='fixture', socket_or_core=world.core, machine_id=None)
        self.assertEqual(space['id'], 'cos-workers-' + placement.group_key(self.owner, target) + '-g1')
        names = self.tab_names(world, build['workspace_id'])
        for member in (build, review, plan, helper):
            print('tab name:', names[member['tab_id']])
        self.assertEqual(names[build['tab_id']], 'ABC-663 readable Workers space and tab · build')
        self.assertEqual(names[review['tab_id']], 'ABC-664 Review PR 1448 placement names · review')
        self.assertEqual(names[plan['tab_id']], 'ABC-665 worker placement rule · plan')
        self.assertEqual(names[helper['tab_id']], 'ABC-665 worker placement rule · helper')
        # One tab per allocation, one pane per tab; the first tab is the anchor shell.
        self.assertEqual(space['tabs'][0]['name'], 'Workers')
        self.assertEqual(len(space['tabs']), 5)
        for tab in space['tabs']:
            self.assertEqual(len(tab['root']['children']), 1)
            self.assertEqual(tab['root']['children'][0]['type'], 'block')
        # The task id and allocation id stay in the terminal labels.
        for member in (build, review, plan, helper):
            labels = world.terminals[member['pane']]['labels']
            self.assertEqual(labels.get('cos.task'), member['task_id'])
            self.assertEqual(labels.get('cos.allocation'), member['allocation_id'])
            self.assertEqual(labels['herdr.tab'], member['tab_id'])
        self.assertTrue(self.open(build['task_id'], 'hc')['already_open'])

    def test_empty_controller_title_and_missing_linear_id_fall_back(self):
        world = self.world('hc')
        world.terminals['t1']['title'] = ''
        task = self.described('fixture')
        member = self.open(task, 'hc')['placement']
        space = self.owned_space(world, member['workspace_id'])
        name = self.tab_names(world, member['workspace_id'])[member['tab_id']]
        print('\nspace name:', space['name'], '| tab name:', name)
        self.assertEqual(space['name'], 'Workers · t1')
        self.assertEqual(name, task[:8] + ' fixture · build')

    def test_status_glyph_in_controller_title_is_not_kept(self):
        world = self.world('hc')
        world.terminals['t1']['title'] = '✳ CoS improvement'
        member = self.open(self.described('fixture', 'build', 'ABC-663'), 'hc')['placement']
        self.assertEqual(self.owned_space(world, member['workspace_id'])['name'], 'Workers · CoS improvement')

    def test_existing_group_and_tabs_are_not_renamed(self):
        import placement
        world = self.world('hc')
        first = self.open(self.described('first', 'build', 'ABC-701'), 'hc')['placement']
        # A group created before the rule: no readable name recorded, its old name in the document.
        registry = placement.read_registry(self.root)
        group = registry['groups'][first['group_key']]
        group.pop('space_name')
        placement.save_registry(self.root, registry)
        space = self.owned_space(world, first['workspace_id'])
        space['name'] = group['name']
        old_tab = next(t for t in space['tabs'] if t['id'] == first['tab_id'])
        old_tab['name'] = first['task_id'] + '-1-worker'
        before = copy.deepcopy(space['tabs'])
        world.terminals['t1']['title'] = 'A new title'
        second = self.open(self.described('second', 'build', 'ABC-702'), 'hc')['placement']
        space = self.owned_space(world, second['workspace_id'])
        self.assertTrue(group['name'].startswith('cos-workers-'))
        self.assertEqual(space['name'], group['name'])
        self.assertEqual(space['tabs'][:2], before)
        self.assertEqual(space['tabs'][2]['name'], 'ABC-702 second · build')

    # (2) Readback after worker-open and the read-only report -----------------------------------

    def drop_tab_after_publication(self, world, task):
        """The document loses the new tab right after worker-open's write (another writer)."""
        import placement
        original = placement.Hc.publish

        def publish(backend, group, member):
            result = original(backend, group, member)
            if member.get('task_id') == task and member['role'] != 'anchor':
                for space in world.doc['spaces']:
                    space['tabs'] = [t for t in space['tabs'] if t['id'] != member['tab_id']]
                world.version += 1
            return result
        return patch.object(placement.Hc, 'publish', publish)

    def test_worker_open_fails_closed_when_the_document_lacks_the_tab(self):
        import placement
        world = self.world('hc')
        task = self.described('fixture', 'build', 'ABC-663')
        with self.drop_tab_after_publication(world, task):
            with self.assertRaises(ValueError) as refused:
                self.open(task, 'hc')
        print('\nworker-open refused:', refused.exception)
        self.assertIn('herdr-app document readback lacks the tab, pane of allocation', str(refused.exception))
        self.assertIn('group-reconcile', str(refused.exception))
        member = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        # Fail closed: the started terminal and its receipts stay recorded and nothing was killed.
        self.assertEqual(world.terminals[member['pane']]['state'], 'live')
        self.assertTrue(Path(member['creation_receipt']).is_file())
        self.assertNotEqual(member['state'], 'ready')
        self.assertFalse(any(c[:2] in (['hc', 'kill'], ['hc', 'rm']) for c in world.calls))
        runs = len([c for c in self.creates(world) if c[0] == 'hc'])
        with self.assertRaises(ValueError):
            self.open(task, 'hc')  # A plain retry never repeats the document write or the run.
        self.assertEqual(len([c for c in self.creates(world) if c[0] == 'hc']), runs)
        # Recovery: group-reconcile puts the tab back, then worker-open finds the open allocation.
        result = self.reconcile(member)
        self.assertEqual(result['republished'], [member['allocation_id']])
        names = self.tab_names(world, member['workspace_id'])
        self.assertEqual(names[member['tab_id']], 'ABC-663 fixture · build')
        reopened = self.open(task, 'hc')
        self.assertTrue(reopened['already_open'])
        self.assertEqual(len([c for c in self.creates(world) if c[0] == 'hc']), runs)
        group = placement.read_registry(self.root)['groups'][member['group_key']]
        self.assertEqual(group['state'], 'ready')

    def test_report_lists_present_and_missing_for_the_creator_only_and_writes_nothing(self):
        import placement
        world = self.world('hc')
        world.terminals['t1']['title'] = 'CoS improvement'
        shown = self.open(self.described('shown', 'build', 'ABC-710'), 'hc')['placement']
        hidden = self.open(self.described('hidden', 'review', 'ABC-711'), 'hc')['placement']
        # Another controller's group in the same registry, whose space is not in the document.
        registry = placement.read_registry(self.root)
        foreign = copy.deepcopy(registry['groups'][shown['group_key']])
        foreign.update(key='f' * 64, creator_owner='hc:fixture#t9', supervisor_owner='hc:fixture#t9',
                       workspace_id='cos-workers-' + 'f' * 64 + '-g1')
        registry['groups']['f' * 64] = foreign
        placement.save_registry(self.root, registry)
        space = self.owned_space(world, shown['workspace_id'])
        space['tabs'] = [t for t in space['tabs'] if t['id'] != hidden['tab_id']]
        registry_bytes = (self.root / 'worker-spaces.json').read_bytes()
        task_bytes = (self.root / hidden['task_id'] / 'task.json').read_bytes()
        document = copy.deepcopy(world.doc)
        calls = len(world.calls)
        report = self.report()
        print('\nvisibility report:', json.dumps(report, ensure_ascii=False, sort_keys=True))
        self.assertTrue(report['read_only'])
        self.assertEqual([g['group_key'] for g in report['groups']], [shown['group_key']])
        group = report['groups'][0]
        self.assertTrue(group['space_present'])
        self.assertEqual(group['document_space_name'], 'Workers · CoS improvement')
        rows = {row['allocation_id']: row for row in group['members']}
        self.assertTrue(rows['anchor']['visible'])
        self.assertTrue(rows[shown['allocation_id']]['visible'])
        self.assertEqual(rows[shown['allocation_id']]['tab_name'], 'ABC-710 shown · build')
        self.assertFalse(rows[hidden['allocation_id']]['tab_present'])
        self.assertFalse(rows[hidden['allocation_id']]['pane_present'])
        self.assertEqual([(m['allocation_id'], m['absent']) for m in report['missing']],
                         [(hidden['allocation_id'], ['tab', 'pane'])])
        self.assertIn('group-reconcile', group['next'])
        # Read-only: no document write, no native mutation, no registry or ledger change.
        new_calls = world.calls[calls:]
        self.assertFalse(any(c[:2] == ['rpc', 'doc.set'] for c in new_calls))
        self.assertFalse(any(c[0] == 'hc' and c[1] not in {'get', 'ls', 'server'} for c in new_calls))
        self.assertEqual(world.doc, document)
        self.assertEqual((self.root / 'worker-spaces.json').read_bytes(), registry_bytes)
        self.assertEqual((self.root / hidden['task_id'] / 'task.json').read_bytes(), task_bytes)
        # The report needs no group key, generation or evidence, and accepts none.
        with self.assertRaises(ValueError):
            tasks.run(tasks.parser().parse_args(['group-reconcile', '--report', '--owner', self.owner,
                '--hc-session', 'fixture', '--group-key', shown['group_key']]), self.root)
        with self.assertRaises(ValueError):
            tasks.run(tasks.parser().parse_args(['group-reconcile', '--owner', self.owner,
                '--hc-session', 'fixture']), self.root)

    # (3) Recovery by group-reconcile -----------------------------------------------------------

    def test_group_reconcile_restores_a_removed_space_with_versioned_write_and_readback(self):
        import placement
        world = self.world('hc')
        world.terminals['t1']['title'] = 'CoS improvement'
        first = self.open(self.described('first', 'build', 'ABC-720'), 'hc')['placement']
        second = self.open(self.described('second', 'plan', 'ABC-721'), 'hc')['placement']
        finished = self.open(self.described('finished', 'build', 'ABC-722'), 'hc')['placement']
        world.terminals[finished['pane']]['state'] = 'finished'
        expected = copy.deepcopy(self.owned_space(world, first['workspace_id']))
        expected['tabs'] = [t for t in expected['tabs'] if t['id'] != finished['tab_id']]
        # The space leaves the document (an app's write or a restart); the terminals stay live.
        world.doc['spaces'] = [s for s in world.doc['spaces'] if s['id'] != first['workspace_id']]
        world.version += 1
        owner_space = copy.deepcopy(world.doc['spaces'][0])
        report = self.report()
        print('\nreport before:', json.dumps(report['missing'], sort_keys=True))
        self.assertFalse(report['groups'][0]['space_present'])
        self.assertEqual(sorted(m['allocation_id'] for m in report['missing']),
                         sorted(['anchor', first['allocation_id'], second['allocation_id']]))
        world.conflicts = 1  # Another writer between read and write: the write rereads, never overwrites.
        sets = len(self.doc_sets(world))
        result = self.reconcile(first)
        print('group-reconcile:', json.dumps(result, sort_keys=True))
        self.assertEqual(result['republished'], ['anchor', first['allocation_id'], second['allocation_id']])
        self.assertEqual([s['allocation_id'] for s in result['skipped']], [finished['allocation_id']])
        restored = self.owned_space(world, first['workspace_id'])
        self.assertIsNotNone(restored)
        print('restored space:', restored['id'], restored['name'], [t['name'] for t in restored['tabs']])
        self.assertEqual(restored['name'], 'Workers · CoS improvement')
        self.assertEqual(restored['tabs'], expected['tabs'])
        self.assertEqual(world.doc['spaces'][0], owner_space)
        self.assertEqual(world.invalid_versions, [])
        self.assertEqual(len(self.doc_sets(world)) - sets, 4)  # three publications, one conflict reread
        receipt = json.loads(Path(result['receipt']['path']).read_text())
        self.assertEqual(receipt['purpose'], 'missing-layout-republication')
        group = placement.read_registry(self.root)['groups'][first['group_key']]
        self.assertEqual(group['republications'][-1]['id'], result['receipt']['id'])
        self.assertEqual(self.report()['missing'], [])
        # Nothing was run, killed or moved, and the group serves the next worker.
        self.assertFalse(any(c[:2] in (['hc', 'kill'], ['hc', 'rm']) for c in world.calls))
        runs = len([c for c in self.creates(world) if c[0] == 'hc'])
        third = self.open(self.described('third', 'build', 'ABC-723'), 'hc')['placement']
        self.assertEqual(third['generation'], 1)
        self.assertEqual(len([c for c in self.creates(world) if c[0] == 'hc']), runs + 1)
        # A second run finds nothing missing and writes nothing.
        sets = len(self.doc_sets(world))
        self.assertEqual(self.reconcile(first)['republished'], [])
        self.assertEqual(len(self.doc_sets(world)), sets)

    def test_group_reconcile_refuses_another_creator_and_a_moved_member(self):
        import placement
        world = self.world('hc')
        member = self.open(self.described('fixture', 'build', 'ABC-730'), 'hc')['placement']
        registry = placement.read_registry(self.root)
        registry['groups'][member['group_key']]['creator_owner'] = 'hc:fixture#t9'
        placement.save_registry(self.root, registry)
        document = copy.deepcopy(world.doc)
        with self.assertRaisesRegex(ValueError, 'only the verified creator'):
            self.reconcile(member)
        self.assertEqual(world.doc, document)
        registry['groups'][member['group_key']]['creator_owner'] = self.owner
        placement.save_registry(self.root, registry)
        # The member's pane now sits in the owner's own space: moved, never relocated back.
        space = self.owned_space(world, member['workspace_id'])
        tab = next(t for t in space['tabs'] if t['id'] == member['tab_id'])
        space['tabs'].remove(tab)
        world.doc['spaces'][0]['tabs'].append(dict(tab, id='owner-moved', root=dict(tab['root'], id='owner-moved')))
        document = copy.deepcopy(world.doc)
        with self.assertRaisesRegex(ValueError, 'moved'):
            self.reconcile(member)
        self.assertEqual(world.doc, document)


    # (4) Review notes of PR 1450 -----------------------------------------------------

    def test_group_displaced_only_by_its_absent_layout_is_republished_by_group_reconcile(self):
        """N1: a worker-open before group-reconcile displaces the group; group-reconcile still recovers it."""
        import placement
        world = self.world('hc')
        world.terminals['t1']['title'] = 'CoS improvement'
        first = self.open(self.described('first', 'build', 'ABC-740'), 'hc')['placement']
        second_task = self.described('second', 'build', 'ABC-741')
        world.doc['spaces'] = [s for s in world.doc['spaces'] if s['id'] != first['workspace_id']]
        world.version += 1
        with self.assertRaises(ValueError) as refused:
            self.open(second_task, 'hc')
        print('\nworker-open refused:', refused.exception)
        self.assertIn('group layout is absent but native members are live', str(refused.exception))
        group = placement.read_registry(self.root)['groups'][first['group_key']]
        self.assertEqual(group['state'], 'displaced')
        drift = group.get('drift')
        report = self.report()
        try:
            result = self.reconcile(first)
        except ValueError as error:
            self.fail('group-reconcile refused a group displaced only by its absent layout: %s' % error)
        print('group-reconcile:', json.dumps(result, sort_keys=True))
        self.assertEqual(result['republished'], ['anchor', first['allocation_id']])
        self.assertEqual(result['restored']['drift'], dict(reason='layout-absent', workspace_id=first['workspace_id']))
        self.assertEqual(result['restored']['republication'], result['receipt']['id'])
        group = placement.read_registry(self.root)['groups'][first['group_key']]
        self.assertEqual(group['state'], 'ready')
        self.assertNotIn('drift', group)
        self.assertEqual(self.owned_space(world, first['workspace_id'])['name'], 'Workers · CoS improvement')
        self.assertEqual(self.report()['missing'], [])
        self.assertFalse(any(c[:2] in (['hc', 'kill'], ['hc', 'rm']) for c in world.calls))
        # The group serves the next worker in the same generation.
        second = self.open(second_task, 'hc')['placement']
        self.assertEqual((second['group_key'], second['generation']), (first['group_key'], 1))
        # The displacement recorded only the absent layout, and the refusal and the report named the
        # command that recovered the group.
        self.assertEqual(drift, dict(reason='layout-absent', workspace_id=first['workspace_id']))
        self.assertIn('republish it: tasks.py group-reconcile --owner %s' % self.owner, str(refused.exception))
        self.assertIn('group-reconcile', report['groups'][0].get('next', ''))

    def test_layout_displaced_group_whose_space_came_back_is_restored_without_a_write(self):
        """N1: the app put the space back after the displacement; group-reconcile only restores the group."""
        import placement
        world = self.world('hc')
        first = self.open(self.described('first', 'build', 'ABC-743'), 'hc')['placement']
        space = self.owned_space(world, first['workspace_id'])
        world.doc['spaces'] = [s for s in world.doc['spaces'] if s['id'] != first['workspace_id']]
        world.version += 1
        with self.assertRaises(ValueError):
            self.open(self.described('second', 'build', 'ABC-744'), 'hc')
        world.doc['spaces'].append(space)
        world.version += 1
        with self.assertRaises(ValueError) as refused:
            self.open(self.described('third', 'build', 'ABC-745'), 'hc')
        sets = len(self.doc_sets(world))
        try:
            result = self.reconcile(first)
        except ValueError as error:
            self.fail('group-reconcile refused a layout-displaced group whose space is back: %s' % error)
        self.assertEqual(result['republished'], [])
        self.assertEqual(len(self.doc_sets(world)), sets)
        self.assertEqual(result['restored']['drift']['reason'], 'layout-absent')
        self.assertNotIn('republication', result['restored'])
        self.assertEqual(placement.read_registry(self.root)['groups'][first['group_key']]['state'], 'ready')
        self.assertEqual(self.open(self.described('fourth', 'build', 'ABC-746'), 'hc')['placement']['generation'], 1)
        self.assertIn('displaced only by its absent layout; republish it: tasks.py group-reconcile',
                      str(refused.exception))

    def test_group_reconcile_still_refuses_a_group_displaced_for_another_reason(self):
        """N1 negative control: only the layout drift is republished; a moved member keeps the old path."""
        import placement
        world = self.world('hc')
        first = self.open(self.described('first', 'build', 'ABC-742'), 'hc')['placement']
        world.doc['spaces'] = [s for s in world.doc['spaces'] if s['id'] != first['workspace_id']]
        world.version += 1
        registry = placement.read_registry(self.root)
        group = registry['groups'][first['group_key']]
        group.update(state='displaced', drift=dict(allocation_id=first['allocation_id'], pane=first['pane'],
                                                   workspace_id='elsewhere', tab_id='elsewhere'))
        placement.save_registry(self.root, registry)
        document = copy.deepcopy(world.doc)
        with self.assertRaisesRegex(ValueError, 'displaced active attempt'):
            self.reconcile(first)
        self.assertEqual(world.doc, document)
        self.assertEqual(placement.read_registry(self.root)['groups'][first['group_key']]['state'], 'displaced')

    def drop_leaf_after_publication(self, world, task):
        """The document keeps the new tab but loses its pane right after worker-open's write."""
        import placement
        original = placement.Hc.publish

        def publish(backend, group, member):
            result = original(backend, group, member)
            if member.get('task_id') == task and member['role'] != 'anchor':
                for space in world.doc['spaces']:
                    for tab in space['tabs']:
                        if tab['id'] == member['tab_id']:
                            tab['root']['children'] = []
                world.version += 1
            return result
        return patch.object(placement.Hc, 'publish', publish)

    def test_group_reconcile_refills_an_own_tab_that_lost_its_pane(self):
        """N2: a missing pane alone is recovered by the group-reconcile the hint names."""
        import placement
        world = self.world('hc')
        task = self.described('pane gone', 'build', 'ABC-750')
        with self.drop_leaf_after_publication(world, task):
            with self.assertRaises(ValueError) as refused:
                self.open(task, 'hc')
        self.assertIn('readback lacks the pane', str(refused.exception))
        self.assertIn('group-reconcile', str(refused.exception))
        member = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        self.assertEqual([(m['allocation_id'], m['absent']) for m in self.report()['missing']],
                         [(member['allocation_id'], ['pane'])])
        # Another worker-open in the group is refused while the tab is empty (its message is checked last).
        with self.assertRaises(ValueError) as other:
            self.open(self.described('other', 'build', 'ABC-751'), 'hc')
        try:
            result = self.reconcile(member)
        except ValueError as error:
            self.fail('group-reconcile refused an own tab that lost its pane: %s' % error)
        print('\ngroup-reconcile:', json.dumps(result, sort_keys=True))
        self.assertEqual(result['republished'], [member['allocation_id']])
        tab = next(t for t in self.owned_space(world, member['workspace_id'])['tabs'] if t['id'] == member['tab_id'])
        self.assertEqual(placement.leaves(tab['root']), [(member['doc_pane'], member['pane'])])
        self.assertEqual(tab['name'], 'ABC-750 pane gone · build')
        self.assertEqual(self.report()['missing'], [])
        self.assertEqual(world.invalid_versions, [])
        self.assertFalse(any(c[:2] in (['hc', 'kill'], ['hc', 'rm']) for c in world.calls))
        runs = len([c for c in self.creates(world) if c[0] == 'hc'])
        self.assertTrue(self.open(task, 'hc')['already_open'])
        self.assertEqual(len([c for c in self.creates(world) if c[0] == 'hc']), runs)
        # The refusal of the other worker-open named the command that recovered the tab.
        self.assertRegex(str(other.exception), 'lost the pane of its live terminal .*group-reconcile')

    def test_empty_own_tab_of_a_finished_terminal_names_the_manual_step(self):
        """N2: when the terminal behind the empty tab has ended, republish cannot help; say what to do."""
        world = self.world('hc')
        task = self.described('pane gone', 'build', 'ABC-752')
        with self.drop_leaf_after_publication(world, task):
            with self.assertRaises(ValueError):
                self.open(task, 'hc')
        member = tasks.read_task(self.root, task)['attempts'][-1]['placement']
        world.terminals[member['pane']]['state'] = 'finished'
        with self.assertRaisesRegex(ValueError, 'is not live; remove the empty tab in the app'):
            self.open(self.described('other', 'build', 'ABC-753'), 'hc')

    def test_space_name_caps_the_controller_title_at_40_characters(self):
        """N4: the controller-title part of a new space name keeps at most 40 characters."""
        import placement
        world = self.world('hc')
        world.terminals['t1']['title'] = 'Chief of Staff improvements ' + 'long words ' * 900
        member = self.open(self.described('fixture', 'build', 'ABC-760'), 'hc')['placement']
        name = self.owned_space(world, member['workspace_id'])['name']
        print('\nspace name:', name)
        self.assertEqual(name, 'Workers · Chief of Staff improvements long words')
        self.assertLessEqual(len(name) - len('Workers · '), 40)
        self.assertEqual(placement.worker_space_name('x' * 100, 't1'), 'Workers · ' + 'x' * 40)
        self.assertEqual(placement.worker_space_name('CoS improvement', 't1'), 'Workers · CoS improvement')

    def test_second_and_later_helper_tabs_of_one_task_carry_their_number(self):
        """N5: `#<n>` from the second helper tab of a task on; the first keeps the plain name."""
        import placement
        world = self.world('hc')
        task = self.described('Plan: worker placement rule', 'plan', 'ABC-770')
        worker = self.open(task, 'hc')['placement']
        placed = []
        for ordinal in (1, 2, 3):
            result = self.helper_call(task, 'hc', credentials=False, ordinal=ordinal)
            self.assertIn('helper', result, result)
            placed.append(result['helper']['placement'])
        names = self.tab_names(world, worker['workspace_id'])
        print('\nhelper tabs:', [names[m['tab_id']] for m in placed])
        self.assertEqual([names[m['tab_id']] for m in placed],
                         ['ABC-770 worker placement rule · helper', 'ABC-770 worker placement rule · helper #2',
                          'ABC-770 worker placement rule · helper #3'])
        self.assertEqual(names[worker['tab_id']], 'ABC-770 worker placement rule · plan')
        # Helper ordinals restart with each attempt; the number counts every helper of the task.
        first, second = dict(ordinal=1), dict(ordinal=1)
        record = dict(id='f' * 32, topic='fixture', attempts=[dict(helpers=[first]), dict(helpers=[second])])
        self.assertEqual(placement.worker_tab_name(record, first), 'ffffffff fixture · helper')
        self.assertEqual(placement.worker_tab_name(record, second), 'ffffffff fixture · helper #2')


if __name__ == '__main__':
    unittest.main()
