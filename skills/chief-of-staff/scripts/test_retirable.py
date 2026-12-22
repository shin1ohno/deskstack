"""tasks.py retirable: one class per cos-* hc terminal (plan 87a217115737471b, section 3; T2-T18).

Fixtures only. A fake hc answers through placement.native (in process) or as an `hc`
binary first on PATH (subprocess), and every ledger root lives under a private HOME.
No real terminal, pane or ledger record is read or changed.

The terminal and task shapes copy the real ones of 2026-12-08 (hc get --json of t4z,
t50, t56, the anchors and the owner's own terminals; the aad0201b task record).
"""
import contextlib
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from unittest.mock import patch

import placement
import tasks

CORE = '291cd54140af2eec23eac1c73622cc15'
SESSION = 'default'
SCRIPTS = Path(tasks.__file__).resolve().parent
T4T, T4X, T45 = 'hc:default#t4t', 'hc:default#t4x', 'hc:default#t45'
RETIRE = {'retire-now', 'retire-finished', 'retire-outside'}


def status_text(detail):
    status = detail.get('status')
    return status.get('state') if isinstance(status, dict) else status


# `hc connect --session NS` for a fake hc binary: newline JSON-RPC over stdio, reads only
# (hello, terminal.get, doc.get) from the directory World.export wrote; anything else is an error.
CONNECT_SERVER = textwrap.dedent('''\
    import json, sys
    from pathlib import Path
    directory = Path(sys.argv[1])
    for line in sys.stdin:
        request = json.loads(line)
        method, params = request.get("method"), request.get("params") or {}
        reply = {"jsonrpc": "2.0", "id": request.get("id")}
        if method == "hello":
            reply["result"] = json.loads((directory / "server.json").read_text())
        elif method == "terminal.get" and (directory / ("get-%s.json" % params.get("terminal"))).is_file():
            reply["result"] = json.loads((directory / ("get-%s.json" % params["terminal"])).read_text())
        elif method == "doc.get":
            reply["result"] = {"version": 7, "value": json.loads((directory / "doc.json").read_text())}
        else:
            reply["error"] = {"code": -32601, "message": "fixture is read-only: " + str(method)}
        sys.stdout.write(json.dumps(reply) + "\\n")
        sys.stdout.flush()
''')


class FakeHc:
    """`hc server status`, `hc ls --all --json` and `hc get --json` over a terminal table."""

    def __init__(self, core=CORE, session=SESSION):
        self.core, self.session = core, session
        self.terminals, self.calls, self.fail, self.proof_owner = {}, [], None, None
        self.doc = {'spaces': []}

    def ls_entry(self, detail):
        entry = {key: detail[key] for key in ('address', 'cwd', 'state', 'turn') if key in detail}
        entry['agent'] = 'claude-code' if detail.get('name') else 'zsh'
        for key in ('name', 'parent'):
            if detail.get(key):
                entry[key] = detail[key]
        if status_text(detail):
            entry['status'] = status_text(detail)
        return entry

    def native(self, argv, env=None, raw=False, timeout=10):
        self.calls.append(list(argv))
        if argv[-1] == 'resolve':
            owner = self.proof_owner
            address = owner.rpartition('#')[2]
            return dict(verified=True, owner=owner, server=self.session, terminal_id=address,
                        method='hc-foreground-ancestry')
        assert argv[0] == 'hc' and env['HC_SESSION'] == self.session, (argv, env.get('HC_SESSION'))
        if self.fail and self.fail in ' '.join(argv):
            raise ValueError('native command failed: injected ' + self.fail)
        args = argv[1:]
        if args == ['server', 'status', '--json']:
            return {'core': {'id': self.core}}
        if args == ['ls', '--all', '--json']:
            return {'hidden_finished': 0, 'machines': [],
                    'terminals': [self.ls_entry(t) for t in self.terminals.values()]}
        if args[:2] == ['get', '--json']:
            if args[2] not in self.terminals:
                raise placement.NativeRejected('native command failed: not_found')
            return copy.deepcopy(self.terminals[args[2]])
        raise AssertionError('unexpected hc call: ' + repr(argv))

    def rpc(self, method, params):
        """`hc connect` for placement.Connect: reads only; a write fails the test."""
        self.calls.append(['rpc', method])
        if self.fail and self.fail == 'connect':
            raise ValueError('document transport closed; stop mutations')
        if method == 'hello':
            return {'core': {'id': self.core}}
        if method == 'terminal.get':
            return copy.deepcopy(self.terminals[params['terminal']])
        if method == 'doc.get':
            return {'version': 7, 'value': copy.deepcopy(self.doc)}
        raise AssertionError('unexpected document RPC: ' + method)


def write_receipt(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, indent=2))
    return str(path), hashlib.sha256(path.read_bytes()).hexdigest()


class World:
    """Two ledger roots under a private HOME plus the fake hc terminal table.

    worker() also writes what placement-prune reads before it mutates, in the shapes
    placement.py writes them: creation and native receipts with their hashes, the
    worker-spaces.json group (one per root and owner) with a live anchor terminal, and
    the herdr-app document with the anchor tab and one tab per worker.
    """

    def __init__(self, base, home=None):
        self.home = Path(home) if home else Path(base) / 'home'
        self.v1 = self.home / '.local/state/chief-of-staff'
        self.v2 = self.home / '.local/state/chief-of-staff-v2'
        for root in (self.v1, self.v2):
            root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.home = self.home.resolve()
        self.v1, self.v2 = self.v1.resolve(), self.v2.resolve()
        self.hc = FakeHc()
        self.next_id = 0x1000
        self.clock = 1796664000000
        self.groups = {}

    def group(self, root, owner):
        """The worker group of (root, owner): registry entry, anchor terminal and document space."""
        found = self.groups.get((str(root), owner))
        if found:
            return found
        key = hashlib.sha256(('%s|%s' % (root, owner)).encode()).hexdigest()
        space = 'cos-workers-%s-g1' % key
        address = 'ta%d' % (len(self.groups) + 1)
        parent = owner.rpartition('#')[2]
        created = self.created()
        labels = {'herdr.space': space, 'herdr.tab': 'cos-anchor-' + key[:32], 'cos.owner': key,
                  'cos.role': 'anchor'}
        detail = self.hc_add(dict(address=address, name='cos-anchor-' + key[:16], keep=False, parent=parent,
                                  state='live', status=None, reported=False, created_ms=created, pid=created % 100000,
                                  argv=['/usr/bin/zsh'], labels=labels,
                                  foreground=dict(pid=created % 100000, argv=['/usr/bin/zsh'])))
        base = root / 'worker-spaces' / key / 'g1' / 'anchor'
        native_path, native_sha = write_receipt(base.with_suffix('.native.json'), detail)
        receipt, sha = write_receipt(base.with_suffix('.json'), {key: detail[key] for key in ('address', 'name', 'cwd')}
                                     | {'state': 'live'})
        anchor = dict(role='anchor', group_key=key, generation=1, pane=address, terminal_id=address,
                      agent_name=detail['name'], cwd=detail['cwd'], parent=parent, expected_parent=parent,
                      created_ms=created, core_id=CORE, workspace_id=space, tab_id=labels['herdr.tab'],
                      labels=placement.allocator_labels(labels), creation_receipt=receipt, creation_sha256=sha,
                      native_receipt=native_path, native_sha256=native_sha)
        found = dict(key=key, generation=1, workspace_id=space, name='cos workers', cwd='/srv/fixture',
                     anchor=anchor, members=[], state='active', history=[], root=root)
        self.groups[(str(root), owner)] = found
        self.hc.doc['spaces'].append(dict(id=space, name='cos workers', folder='/srv/fixture', tabs=[]))
        self.place_tab(space, anchor['tab_id'], address)
        self.save_registry(root)
        return found

    def place_tab(self, space, tab_id, address):
        """Put address in its own tab of space, dropping any older tab that showed the same address."""
        for item in self.hc.doc['spaces']:
            item['tabs'] = [tab for tab in item['tabs']
                            if address not in [leaf for _, leaf in placement.leaves(tab['root'])]]
        target = next(item for item in self.hc.doc['spaces'] if item['id'] == space)
        target['tabs'].append(dict(id=tab_id, name=tab_id, root=dict(id='row-' + tab_id, type='row', children=[
            dict(id='pane-' + address, type='block', content=dict(terminal=address))])))

    def save_registry(self, root):
        groups = {item['key']: {k: v for k, v in item.items() if k != 'root'}
                  for item in self.groups.values() if item['root'] == root}
        (root / 'worker-spaces.json').write_text(json.dumps(dict(version=1, groups=groups), indent=2))

    def created(self):
        self.clock += 1000
        return self.clock

    def task_id(self):
        self.next_id += 1
        return '%016x' % (0xaad0201b00000000 + self.next_id)

    def controller(self, address, state='live', status='working'):
        """The owner's own terminals: no name, keep, no parent (t3p, t3j, t4t, t4x shapes)."""
        return self.hc_add(dict(address=address, name=None, keep=True, parent=None, state=state,
                                status=status if state == 'live' else None, argv=['/usr/bin/zsh'],
                                labels={'herdr.seen': '0', 'herdr.space': 'sp999df3a716505152a66b7b4eba522cf1',
                                        'herdr.tab': 'tb' + address}))

    def anchor(self, address, parent, state='live', name=None, labels=None):
        key = 'd86b1bc6e794dce3c97726f2953ee1506ba1e6627fee46851f92012da9a368e8'
        return self.hc_add(dict(address=address, name=name or 'cos-anchor-063d98822f0df2ed', keep=False,
                                parent=parent, state=state, status=None, argv=['/usr/bin/zsh'],
                                labels=labels if labels is not None else {
                                    'cos.owner': key, 'cos.role': 'anchor',
                                    'herdr.space': 'cos-workers-' + key + '-g1',
                                    'herdr.tab': 'cos-anchor-2532e270ddee3f91b41890f3f8d70d10'}))

    def hc_add(self, detail):
        detail.setdefault('created_ms', self.created())
        detail.setdefault('cwd', '/srv/fixture')
        detail.setdefault('turn', 1)
        detail.setdefault('notify', False)
        detail.setdefault('die_with_parent', False)
        detail.setdefault('finished_ms', self.clock + 500 if detail['state'] == 'finished' else None)
        detail.setdefault('status_ms', self.clock + 400)
        self.hc.terminals[detail['address']] = detail
        return detail

    def worker(self, address, task_state, owner, root=None, hc_state='live', status='done',
               slug='agy-trust', attempt_change=None, task_change=None, argv_root=None, receipts=True):
        """A placed hc worker of one ledger task, both sides agreeing as in the t4z record.

        receipts=False leaves out the creation receipts and the registry entry, as in the
        review's recurring-block case: placement-prune then refuses "missing creation receipt".
        """
        root = Path(root or self.v1)
        task_id = self.task_id()
        name = 'cos-%s-%s-1' % (slug, task_id[:8])
        parent = owner.rpartition('#')[2]
        allocation = task_id + task_id
        created = self.created()
        group = self.group(root, owner) if receipts and root.is_relative_to(self.home) else None
        key = group['key'] if group else 'd86b1bc6'
        space = group['workspace_id'] if group else 'cos-workers-d86b1bc6-g1'
        labels = {'herdr.space': space, 'herdr.tab': 'cos-tab-' + allocation, 'cos.owner': key,
                  'cos.allocation': allocation}
        member = dict(allocation_id=allocation, group_key=key, generation=1, role='worker',
                      task_id=task_id, attempt=1, creator_owner=owner,
                      target=dict(route='hc', session=SESSION, socket_or_core=CORE, machine_id=None),
                      agent_name=name, kind='claude', pane=address, terminal_id=address, core_id=CORE,
                      created_ms=created, parent=parent, expected_parent=parent, cwd='/srv/fixture',
                      workspace_id=space, tab_id=labels['herdr.tab'], labels=dict(labels),
                      creation_receipt=str(root / task_id / 'placement-1' / (allocation + '.json')))
        attempt = dict(number=1, route='hc', kind='claude', pane=address, terminal_id=address, agent=name,
                       requested_model='opus', model='opus', observed_model='claude-opus-5-5',
                       effort='high', observed_effort='high', native_session=None,
                       observed_session='0bd6908c-fed8-4dd0-9956-8ce05d7f695b', placement=member)
        attempt.update(attempt_change or {})
        task = dict(id=task_id, owner=owner, state=task_state, topic='fixture ' + slug,
                    envelope_receipt='abee6ffdab344386b9a2e1d16cd14307', report_pending=True,
                    attempts=[attempt], history=[])
        task.update(task_change or {})
        (root / task_id).mkdir(mode=0o700)
        detail = self.hc_add(dict(
            address=address, name=name, keep=False, parent=parent, state=hc_state, created_ms=created,
            status={'app': 'claude-code', 'state': status} if hc_state == 'live' and status else None,
            labels=labels, cwd='/srv/fixture',
            argv=['/usr/bin/env', '-u', 'CLAUDE_CODE_EFFORT_LEVEL', '-u', 'COS_CONTROLLER_PANE',
                  'CLAUDE_CODE_DISABLE_CLAUDE_MDS=1', 'PATH=/usr/bin:/bin',
                  'COS_WORKER_TASK_ID=' + task_id, 'COS_WORKER_ATTEMPT=1',
                  'COS_STATE_DIR=' + str(argv_root or root), 'claude', '--name', name, '--model', 'opus',
                  'You are the worker for Chief of Staff task %s attempt 1 (x=1).' % task_id]))
        if group:
            native = dict(detail, state='live', status=None, finished_ms=None)
            path = Path(member['creation_receipt'])
            member['native_receipt'], member['native_sha256'] = write_receipt(path.with_suffix('.native.json'), native)
            member['creation_receipt'], member['creation_sha256'] = write_receipt(
                path, {key: native[key] for key in ('address', 'name', 'cwd', 'state')})
            group['members'] = [item for item in group['members'] if item['pane'] != address] + [member]
            self.place_tab(space, member['tab_id'], address)
            self.save_registry(root)
        (root / task_id / 'task.json').write_text(json.dumps(task, indent=2))
        return task_id

    def outside(self, address, parent, status='done', hc_state='live', outcome=None, labels=None,
                name='cos-rs-s44rv-oob'):
        """A worker started with plain `hc run` outside the ledger (the t56 shape)."""
        found = {'cos.ledger': 'outside', 'cos.task': '730a45bb056846a9'}
        if outcome:
            found['cos.outcome'] = outcome
        found.update(labels or {})
        return self.hc_add(dict(address=address, name=name, keep=False, parent=parent, state=hc_state,
                                status={'app': 'codex', 'state': status} if hc_state == 'live' else None,
                                labels=found, argv=['env', '-u', 'OPENAI_API_KEY', 'codex', '--no-daemon',
                                                    'You are the review worker (outside the ledger).']))

    def edit_task(self, task_id, root=None, **change):
        path = (root or self.v1) / task_id / 'task.json'
        task = json.loads(path.read_text())
        for key, value in change.items():
            if key == 'attempt':
                task['attempts'][-1].update(value)
            elif key == 'placement':
                task['attempts'][-1]['placement'].update(value)
            else:
                task[key] = value
        path.write_text(json.dumps(task, indent=2))

    @contextlib.contextmanager
    def patched(self):
        with patch.object(placement, 'native', self.hc.native), \
                patch.object(placement.Connect, '__enter__', lambda connection: connection), \
                patch.object(placement.Connect, '__exit__', lambda *args: None), \
                patch.object(placement.Connect, 'request', lambda connection, method, params: self.hc.rpc(
                    method, params)), \
                patch.object(Path, 'home', return_value=self.home), \
                patch.dict(os.environ, {'HOME': str(self.home)}):
            for key in ('HC_SOCKET', 'COS_CALLER_CONTEXT'):
                os.environ.pop(key, None)
            yield

    def export(self, directory):
        """Pre-rendered answers for a fake `hc` binary: server.json, ls.json, get-<address>.json, doc.json."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'server.json').write_text(json.dumps({'core': {'id': self.hc.core}}))
        (directory / 'ls.json').write_text(json.dumps(self.hc.native(['hc', 'ls', '--all', '--json'],
                                                                     env={'HC_SESSION': self.hc.session})))
        for address, detail in self.hc.terminals.items():
            (directory / ('get-%s.json' % address)).write_text(json.dumps(detail))
        (directory / 'doc.json').write_text(json.dumps(self.hc.doc))
        (directory / 'connect.py').write_text(CONNECT_SERVER)

    def report(self, caller, address=None):
        self.hc.proof_owner = caller
        with self.patched():
            return tasks.retirable(caller, SESSION, address)

    def classes(self, caller, address=None):
        return {row['address']: row['class'] for row in self.report(caller, address)['terminals']}

    def row(self, caller, address):
        rows = [row for row in self.report(caller)['terminals'] if row['address'] == address]
        if len(rows) != 1:
            raise AssertionError('expected one row for %s, got %r' % (address, rows))
        return rows[0]


def retire_command(task_id, owner, address):
    return 'bash %s %s %s %s %s' % (shlex.quote(str(SCRIPTS / 'retire-worker.sh')), task_id, owner, SESSION, address)


class RetirableClassTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='retirable-')
        self.addCleanup(tmp.cleanup)
        self.world = World(tmp.name)
        for address in ('t3p', 't3j', 't4t', 't4x'):
            self.world.controller(address)
        self.world.controller('t45', state='finished')

    def test_t02_accepted_owned_settled_worker_is_retire_now_with_the_exact_command(self):
        task = self.world.worker('t60', 'accepted', T4T)
        row = self.world.row(T4T, 't60')
        self.assertEqual((row['class'], row['task_id'], row['root']), ('retire-now', task, str(self.world.v1)))
        self.assertEqual(row['next'], retire_command(task, T4T, 't60'))
        report = self.world.report(T4T)
        self.assertEqual([item['address'] for item in report['retire']], ['t60'])
        cancelled = self.world.worker('t61', 'cancelled', T4T, status='idle')
        self.assertEqual(self.world.row(T4T, 't61')['class'], 'retire-now')
        self.assertEqual(self.world.row(T4T, 't61')['next'], retire_command(cancelled, T4T, 't61'))

    def test_t03_finished_unpruned_worker_is_retire_finished(self):
        task = self.world.worker('t50', 'accepted', T4T, hc_state='finished', status=None)
        row = self.world.row(T4T, 't50')
        self.assertEqual(row['class'], 'retire-finished')
        self.assertEqual(row['next'], retire_command(task, T4T, 't50'))

    def test_t04_finished_pruned_not_removed_worker_is_retire_finished(self):
        """Race R2: a crash between placement-prune and hc rm; a rerun converges."""
        task = self.world.worker('t4w', 'cancelled', T4T, hc_state='finished', status=None)
        self.world.edit_task(task, attempt={'placement_retired': {'path': 'x', 'sha256': '0' * 64}})
        self.assertEqual(self.world.row(T4T, 't4w')['class'], 'retire-finished')

    def test_t05_working_blocked_unknown_or_no_status_is_working_and_never_retired(self):
        for index, status in enumerate(('working', 'blocked', 'unknown', None)):
            with self.subTest(status=status):
                address = 't7%d' % index
                self.world.worker(address, 'accepted', T4T, status=status)
                row = self.world.row(T4T, address)
                self.assertEqual(row['class'], 'working')
                self.assertIsNone(row['next'])
                self.assertNotIn(address, [item['address'] for item in self.world.report(T4T)['retire']])

    def test_t06_worker_of_another_live_controller_is_foreign(self):
        self.world.worker('t4z', 'accepted', T4X)
        row = self.world.row(T4T, 't4z')
        self.assertEqual((row['class'], row['owner_state']), ('foreign', 'live'))
        self.assertIsNone(row['next'])
        self.assertEqual(self.world.row(T4X, 't4z')['class'], 'retire-now')

    def test_t07_worker_of_a_finished_or_absent_owner_is_orphan_with_the_takeover_command(self):
        task = self.world.worker('t4r', 'reviewing', T45, root=self.world.v2,
                                 attempt_change={'observed_model': None})
        row = self.world.row('hc:default#t3j', 't4r')
        self.assertEqual((row['class'], row['owner_state']), ('orphan', 'finished'))
        self.assertIn('COS_STATE_DIR=' + shlex.quote(str(self.world.v2)), row['next'])
        self.assertIn('takeover.py --from hc:default#t45 --to hc:default#t3j --include-retirement-due', row['next'])
        self.assertIn('--dry-run', row['next'])
        self.assertEqual(row['gate'], 'observe')
        del self.world.hc.terminals['t45']
        absent = self.world.row('hc:default#t3j', 't4r')
        self.assertEqual((absent['class'], absent['owner_state'], absent['task_id']), ('orphan', 'absent', task))

    def test_t08_owner_on_another_core_or_namespace_is_never_orphan(self):
        """B2 owner-key collision: the same owner key on another core names another terminal."""
        moved = self.world.worker('t80', 'accepted', 'hc:default#t46')
        self.world.edit_task(moved, placement={'core_id': 'old-core', 'target': dict(
            route='hc', session=SESSION, socket_or_core='old-core', machine_id=None)})
        other = self.world.worker('t81', 'accepted', 'hc:other#t45')
        classes = self.world.classes(T4T)
        self.assertEqual(classes['t80'], 'ambiguous')
        self.assertEqual(classes['t81'], 'foreign')
        self.assertTrue(other)

    def test_t09_anchor_is_never_listed_for_retirement(self):
        self.world.anchor('t4y', 't4t')
        self.world.anchor('t4v', 't4t', state='finished', name='cos-anchor-db4decf51aa2375b')
        self.world.anchor('t3x', 't4t', name='cos-group-shell', labels={'cos.role': 'anchor', 'cos.owner': 'k'})
        corrupted = self.world.worker('t90', 'accepted', T4T)
        self.world.edit_task(corrupted, placement={'role': 'anchor'})
        report = self.world.report(T4T)
        classes = {row['address']: row['class'] for row in report['terminals']}
        self.assertEqual([classes[a] for a in ('t4y', 't4v', 't3x')], ['anchor'] * 3)
        self.assertNotIn(classes['t90'], RETIRE)
        # The retirement gate refuses it first; the prune check's own anchor refusal is a second line.
        self.assertEqual(classes['t90'], 'gate-blocked:placement')
        self.assertEqual(report['retire'], [])
        for address in ('t4y', 't4v', 't3x'):
            self.assertEqual(self.world.classes(T4T, address), {address: 'anchor'})

    def test_t10_owner_own_terminals_are_not_cos_and_not_listed(self):
        kept = self.world.worker('t91', 'accepted', T4T)
        self.world.hc.terminals['t91']['keep'] = True
        report = self.world.report(T4T)
        listed = {row['address'] for row in report['terminals']}
        self.assertFalse(listed & {'t3p', 't3j', 't4t', 't4x', 't45', 't91'}, listed)
        self.assertEqual(report['retire'], [])
        self.assertTrue(kept)
        self.world.hc_add(dict(address='t92', name='build-shell', keep=False, parent='t4t', state='live',
                               status=None, argv=['/usr/bin/zsh'], labels={}))
        for address in ('t3j', 't4t', 't91', 't92'):
            self.assertEqual(self.world.classes(T4T, address), {address: 'not-cos'})

    def test_t11_identity_mismatch_is_ambiguous(self):
        """Race R3: the address is reused or the terminal replaced between list and retire."""
        cases = {
            'created_ms': lambda task, root: self.world.hc.terminals['t95'].update(created_ms=1),
            'pane': lambda task, root: self.world.edit_task(task, placement={'pane': 't96'}),
            'name': lambda task, root: self.world.hc.terminals['t95'].update(name='cos-other-%s-1' % task[:8]),
            'root': lambda task, root: self.world.edit_task(task, placement={
                'creation_receipt': str(self.world.v2 / task / 'placement-1' / 'x.json')}),
        }
        for label, change in cases.items():
            with self.subTest(mismatch=label):
                self.world.hc.terminals.pop('t95', None)
                task = self.world.worker('t95', 'accepted', T4T)
                self.assertEqual(self.world.row(T4T, 't95')['class'], 'retire-now')
                change(task, self.world.v1)
                row = self.world.row(T4T, 't95')
                self.assertEqual(row['class'], 'ambiguous')
                self.assertIn('do not retire', row['next'])

    def test_t12_starting_with_unknown_start_is_gate_blocked_naming_recover_start(self):
        task = self.world.worker('t54', 'starting', T4T, attempt_change={
            'native_start': {'state': 'unknown'}, 'start_unknown': True}, task_change={'envelope_receipt': None})
        row = self.world.row(T4T, 't54')
        self.assertEqual(row['class'], 'gate-blocked:recover-start')
        self.assertIn('tasks.py recover-start %s --owner %s' % (task, T4T), row['next'])

    def test_t13_reviewing_unobserved_is_gate_blocked_naming_observe(self):
        task = self.world.worker('t4r', 'reviewing', T4T, attempt_change={'observed_model': None})
        row = self.world.row(T4T, 't4r')
        self.assertEqual(row['class'], 'gate-blocked:observe')
        self.assertIn('tasks.py observe %s --owner %s' % (task, T4T), row['next'])

    def test_t12_t13_each_gate_refusal_names_the_step_that_clears_it(self):
        received = self.world.worker('t30', 'running', T4T, task_change={'envelope_receipt': None})
        (self.world.v1 / received / 'envelope-1.json').write_text('{}')
        self.world.worker('t31', 'running', T4T, task_change={'envelope_receipt': None})
        self.world.worker('t32', 'reviewing', T4T, task_change={'envelope_receipt': None})
        self.world.worker('t33', 'needs-user', T4T, task_change={'worker_settled': False})
        classes = self.world.classes(T4T)
        self.assertEqual([classes[a] for a in ('t30', 't31', 't32', 't33')],
                         ['gate-blocked:receive', 'gate-blocked:inspect', 'gate-blocked:receive',
                          'gate-blocked:settle'])

    def test_t12_queued_running_or_retry_worker_is_inspect_never_a_cancellation(self):
        """Review N1: an idle worker of a live task may be waiting on a question; cancelling is the owner's call."""
        for index, state in enumerate(('queued', 'running', 'retry')):
            with self.subTest(state=state):
                address = 't3%s' % 'abc'[index]
                self.world.worker(address, state, T4T, status='idle', task_change={'envelope_receipt': None})
                row = self.world.row(T4T, address)
                self.assertEqual(row['class'], 'gate-blocked:inspect')
                self.assertTrue(row['next'].startswith(tasks.INSPECT), row['next'])
                self.assertIn('owner decision', row['next'])
                self.assertNotIn('--state cancelled', row['next'])
                self.assertNotIn('tasks.py', row['next'])

    def test_t14_worker_root_is_read_from_its_argv_within_the_allow_list(self):
        v2_task = self.world.worker('t4s', 'accepted', T4T, root=self.world.v2)
        row = self.world.row(T4T, 't4s')
        self.assertEqual((row['class'], row['root'], row['task_id']), ('retire-now', str(self.world.v2), v2_task))
        outside_root = Path(tempfile.mkdtemp(prefix='ledger-outside-home-'))
        self.addCleanup(shutil.rmtree, outside_root, True)
        self.world.worker('t40', 'accepted', T4T, root=outside_root)
        empty = self.world.home / '.local/state/empty'
        empty.mkdir()
        self.world.worker('t41', 'accepted', T4T, argv_root=empty)
        link = self.world.home / '.local/state/link'
        link.symlink_to(outside_root)
        self.world.worker('t42', 'accepted', T4T, root=outside_root, argv_root=link)
        classes = self.world.classes(T4T)
        self.assertEqual([classes[a] for a in ('t40', 't41', 't42')], ['unrecorded'] * 3)

    def test_t15_outside_ledger_workers_need_parent_outcome_and_no_allocation(self):
        self.world.outside('t56', 't4t')
        self.world.outside('t57', 't4t', outcome='accepted', name='cos-cosfix-1208')
        self.world.outside('t5v', 't4t', hc_state='finished', outcome='cancelled', name='cos-cosfix-rv')
        self.world.outside('t5a', 't4x', outcome='accepted', name='cos-other-oob')
        self.world.outside('t5b', 't4t', outcome='accepted', labels={'cos.allocation': 'a'}, name='cos-b-oob')
        self.world.outside('t5c', 't4t', outcome='accepted', labels={'herdr.tab': 'tab'}, name='cos-c-oob')
        self.world.outside('t5d', 't4t', outcome='accepted', labels={'cos.role': 'helper'}, name='cos-d-oob')
        self.world.outside('t5e', 't4t', outcome='merged', name='cos-e-oob')
        classes = self.world.classes(T4T)
        self.assertEqual(classes['t56'], 'outside-open')
        self.assertEqual(self.world.row(T4T, 't56')['next'], 'HC_SESSION=default hc label t56 cos.outcome=accepted')
        self.assertEqual([classes['t57'], classes['t5v']], ['retire-outside', 'retire-outside'])
        self.assertEqual(self.world.row(T4T, 't57')['next'], 'bash %s --outside %s default t57' % (
            shlex.quote(str(SCRIPTS / 'retire-worker.sh')), T4T))
        self.assertEqual(classes['t5a'], 'foreign')
        self.assertEqual([classes[a] for a in ('t5b', 't5c', 't5d')], ['ambiguous'] * 3)
        self.assertEqual(classes['t5e'], 'outside-open')
        self.assertEqual(sorted(item['address'] for item in self.world.report(T4T)['retire']), ['t57', 't5v'])

    def test_t16_agent_route_attempts_are_ignored(self):
        agent = self.world.task_id()
        (self.world.v1 / agent).mkdir()
        (self.world.v1 / agent / 'task.json').write_text(json.dumps(dict(
            id=agent, owner=T4T, state='accepted', attempts=[dict(number=1, route='agent', kind='claude')])))
        report = self.world.report(T4T)
        self.assertNotIn(agent, [row.get('task_id') for row in report['terminals']])
        switched = self.world.worker('t43', 'accepted', T4T)
        self.world.edit_task(switched, attempt={'route': 'agent', 'placement': None})
        self.assertEqual(self.world.row(T4T, 't43')['class'], 'ambiguous')

    def test_t18_incident_replay_gives_the_expected_classes(self):
        """The 2026-12-08 hc inventory and task records (probes/hc-ls-all.json, plan section 9)."""
        world = self.world
        world.controller('t3f')
        for address in ('t3y', 't53', 't69', 't6h', 't6j'):
            world.controller(address, state='finished')
        world.anchor('t3x', 't3p', name='cos-anchor-bb63714ac3e76a8d')
        world.anchor('t4f', 't45', name='cos-anchor-220431d8ff74df55')
        world.anchor('t4v', 't4t', state='finished', name='cos-anchor-db4decf51aa2375b')
        world.anchor('t4y', 't4x')
        world.worker('t4r', 'reviewing', T45, root=world.v2, slug='agy-credit', attempt_change={'observed_model': None})
        running = world.worker('t4s', 'running', T45, root=world.v2, slug='observe-cwd',
                               task_change={'envelope_receipt': None})
        (world.v2 / running / 'envelope-1.json').write_text('{}')
        world.worker('t4w', 'cancelled', T4T, hc_state='finished', status=None, slug='rs-s44')
        for address, slug in (('t4z', 'agy-trust'), ('t51', 'route-reframe'), ('t52', 'quota-auto'),
                              ('t5w', 'route-derive')):
            world.worker(address, 'accepted', T4X, slug=slug)
        world.worker('t50', 'accepted', T4T, hc_state='finished', status=None, slug='rs-s44k')
        world.worker('t54', 'starting', T4T, slug='rs-aptplan', task_change={'envelope_receipt': None},
                     attempt_change={'native_start': {'state': 'unknown'}, 'start_unknown': True})
        world.outside('t56', 't4t')
        world.outside('t57', 't4t', name='cos-cosfix-1208')
        world.outside('t5v', 't4t', name='cos-cosfix-rv')
        for address, name in (('t6k', 'cos-rs-s47-oob'), ('t6m', 'cos-rs-fu-oob'), ('t6n', 'cos-rs-s5-oob')):
            world.outside(address, 't4t', status='working', name=name)
        views = {T4T: world.classes(T4T), T4X: world.classes(T4X), 'hc:default#t3j': world.classes('hc:default#t3j')}
        owner_view = {'t4r': 'hc:default#t3j', 't4s': 'hc:default#t3j', 't4w': T4T, 't4z': T4X, 't50': T4T,
                      't51': T4X, 't52': T4X, 't54': T4T, 't56': T4T, 't57': T4T, 't5v': T4T, 't5w': T4X,
                      't6k': T4T, 't6m': T4T, 't6n': T4T}
        expected = {'t4r': 'orphan', 't4s': 'orphan', 't4w': 'retire-finished', 't4z': 'retire-now',
                    't50': 'retire-finished', 't51': 'retire-now', 't52': 'retire-now',
                    't54': 'gate-blocked:recover-start', 't56': 'outside-open', 't57': 'outside-open',
                    't5v': 'outside-open', 't5w': 'retire-now', 't6k': 'working', 't6m': 'working',
                    't6n': 'working'}
        self.assertEqual({address: views[viewer][address] for address, viewer in owner_view.items()}, expected)
        for view in views.values():
            self.assertEqual({address: view[address] for address in ('t3x', 't4f', 't4v', 't4y')},
                             dict.fromkeys(('t3x', 't4f', 't4v', 't4y'), 'anchor'))
            self.assertFalse(set(view) & {'t3f', 't3j', 't3p', 't4t', 't4x', 't45', 't3y', 't53'})
            # 19 terminals of the incident plus the anchor of each worker group the fixture records.
            groups = {group['anchor']['pane'] for group in world.groups.values()}
            self.assertEqual({address: view[address] for address in groups}, dict.fromkeys(groups, 'anchor'))
            self.assertEqual(len(view), 19 + len(groups))
        self.assertEqual({a for a, c in views[T4X].items() if c in RETIRE}, {'t4z', 't51', 't52', 't5w'})
        self.assertEqual({a for a, c in views[T4T].items() if c in RETIRE}, {'t4w', 't50'})
        self.assertEqual({a for a, c in views[T4X].items() if c == 'foreign'},
                         {'t4w', 't50', 't54', 't56', 't57', 't5v'})



class RetirablePruneTest(unittest.TestCase):
    """B1 (review e11d7ad4783b4811): a row placement-prune would refuse is gate-blocked:prune, never a retire class."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='retirable-prune-')
        self.addCleanup(self.tmp.cleanup)
        self.worlds = 0

    def fresh(self):
        self.worlds += 1
        world = World(Path(self.tmp.name) / str(self.worlds))
        for address in ('t3j', 't4t', 't4x'):
            world.controller(address)
        return world

    def group(self, world, owner=T4T):
        return world.groups[(str(world.v1), owner)]

    def edit_json(self, path, change):
        value = json.loads(path.read_text())
        change(value)
        path.write_text(json.dumps(value, indent=2))

    def assert_prune_blocked(self, world, address, refusal):
        row = world.row(T4T, address)
        self.assertEqual((row['class'], row['gate']), ('gate-blocked:prune', 'prune'), row)
        self.assertIn(refusal, row['prune_refusal'])
        self.assertTrue(row['next'].startswith(tasks.INSPECT), row['next'])
        self.assertNotIn('retire-worker.sh', row['next'])
        self.assertNotIn(address, [item['address'] for item in world.report(T4T)['retire']])

    def test_t44_prune_ready_rows_stay_retire_classes_and_hc_sees_only_reads(self):
        world = self.fresh()
        task = world.worker('t60', 'accepted', T4T)
        world.worker('t50', 'cancelled', T4T, hc_state='finished', status=None)
        report = world.report(T4T)
        self.assertEqual({row['address']: row['class'] for row in report['retire']},
                         {'t60': 'retire-now', 't50': 'retire-finished'})
        self.assertEqual(world.row(T4T, 't60')['next'], retire_command(task, T4T, 't60'))
        verbs = {tuple(call[1:3]) for call in world.hc.calls if call[0] == 'hc'}
        self.assertEqual(verbs, {('server', 'status'), ('ls', '--all'), ('get', '--json')})
        self.assertEqual({call[1] for call in world.hc.calls if call[0] == 'rpc'}, {'hello', 'terminal.get', 'doc.get'})

    def test_t44_each_prune_refusal_makes_the_row_gate_blocked_prune(self):
        """One row per refusal placement-prune makes before it mutates (placement.prune_preconditions,
        Hc.prune_check and Hc.prune_layout)."""
        def receipt(world, task):
            world.edit_task(task, placement={'creation_sha256': None})

        def native_hash(world, task):
            member = json.loads((world.v1 / task / 'task.json').read_text())['attempts'][-1]['placement']
            Path(member['native_receipt']).write_text('{}')

        def generation(world, task):
            self.edit_json(world.v1 / 'worker-spaces.json',
                           lambda value: value['groups'][self.group(world)['key']].update(generation=2))

        def registry_group(world, task):
            self.edit_json(world.v1 / 'worker-spaces.json', lambda value: value['groups'].clear())

        def anchor_gone(world, task):
            del world.hc.terminals[self.group(world)['anchor']['pane']]

        def anchor_finished(world, task):
            world.hc.terminals[self.group(world)['anchor']['pane']]['state'] = 'finished'

        def anchor_busy(world, task):
            terminal = world.hc.terminals[self.group(world)['anchor']['pane']]
            terminal['foreground'] = dict(pid=terminal['pid'] + 1, argv=['vim'])

        def anchor_agent(world, task):
            world.hc.terminals[self.group(world)['anchor']['pane']]['reported'] = True

        def moved(world, task):
            space = world.hc.doc['spaces'][0]
            tab = next(item for item in space['tabs'] if 't60' in str(item))
            space['tabs'].remove(tab)
            world.hc.doc['spaces'].append(dict(id='elsewhere', name='x', folder='/', tabs=[tab]))

        def split_tab(world, task):
            tab = next(item for item in world.hc.doc['spaces'][0]['tabs'] if 't60' in str(item))
            tab['root']['children'].append(dict(id='pane-user', type='block', content=dict(mod='viewer')))

        def drifted(world, task):
            world.hc.terminals['t60']['cwd'] = '/elsewhere'

        def controller_group(world, task):
            world.hc.terminals['t4t']['labels']['herdr.space'] = self.group(world)['workspace_id']

        def other_controller(world, task):  # a controller known only from a task owner in the root
            other = world.v1 / 'aad0201bffff0001'
            other.mkdir(mode=0o700)
            (other / 'task.json').write_text(json.dumps(dict(id=other.name, owner=T4X, state='running'), indent=2))
            world.hc.terminals['t4x']['labels']['herdr.space'] = self.group(world)['workspace_id']

        cases = [('receipt', receipt, 'missing creation receipt or hash'),
                 ('native receipt', native_hash, 'creation receipt hash changed'),
                 ('generation', generation, 'ambiguous/missing historical generation'),
                 ('registry group', registry_group, 'allocation group is absent from registry'),
                 ('anchor gone', anchor_gone, 'retained anchor is absent'),
                 ('anchor finished', anchor_finished, 'retained anchor is absent'),
                 ('anchor busy', anchor_busy, 'anchor shell/foreground/location changed'),
                 ('anchor agent', anchor_agent, 'live_agent'),
                 ('moved tab', moved, 'moved allocations are excluded from automatic retirement'),
                 ('split tab', split_tab, 'foreign/mod/split/unrecognized tree in owned space'),
                 ('identity', drifted, 'hc native identity/labels/notification differs from receipt'),
                 ('controller group', controller_group, 'controller group cannot be pruned'),
                 ('another controller in the group', other_controller, 'controller group cannot be pruned')]
        for name, change, refusal in cases:
            with self.subTest(refusal=name):
                world = self.fresh()
                task = world.worker('t60', 'accepted', T4T)
                self.assertEqual(world.row(T4T, 't60')['class'], 'retire-now')
                change(world, task)
                self.assert_prune_blocked(world, 't60', refusal)

    def test_t44_quick_controller_scan_matches_the_full_scan(self):
        """retirable reads the root once through _task_records (controller_spaces quick=True); every
        answer, or the refusal, is the one placement-prune's full read_bytes scan gives."""
        world = self.fresh()
        world.worker('t60', 'accepted', T4T)
        backend = types.SimpleNamespace(controller='t4t', target=dict(route='hc', session=SESSION))
        inventory = dict(panes={key: dict(workspace_id='space-' + key) for key in ('t4t', 't4x', 't7a', 't7b')},
                         terminals={})

        def task(name, body):
            (world.v1 / name).mkdir(mode=0o700, exist_ok=True)
            (world.v1 / name / 'task.json').write_text(body)

        def same(label):
            answers = []
            for quick in (False, True):
                try:
                    answers.append(('spaces', sorted(placement.controller_spaces(world.v1, backend, inventory,
                                                                                 quick=quick))))
                except Exception as error:  # noqa: BLE001 - the refusal itself is compared
                    answers.append(('refused', type(error).__name__))
            self.assertEqual(answers[0], answers[1], label)
            return answers[1]

        self.assertEqual(same('baseline'), ('spaces', ['space-t4t']))
        task('.hidden-dir', json.dumps(dict(owner='hc:%s#t7a' % SESSION)))
        task('escaped', '{"owner": "hc:%s\\u0023t7b"}' % SESSION)
        (world.v1 / 'not-a-dir').write_text('{}')
        (world.v1 / 'no-task').mkdir(mode=0o700)
        self.assertEqual(same('hidden dir and escaped owner'), ('spaces', ['space-t4t', 'space-t7a', 'space-t7b']))
        for label, build, refusal in (
                ('linked task dir', lambda: (world.v1 / 'linked').symlink_to(world.v1 / 'escaped'), 'ValueError'),
                ('linked task.json', lambda: (world.v1 / 'link-file').mkdir(mode=0o700) or
                 (world.v1 / 'link-file' / 'task.json').symlink_to(world.v1 / 'escaped' / 'task.json'), 'ValueError'),
                ('task.json is a directory', lambda: (world.v1 / 'dir-file' / 'task.json').mkdir(parents=True),
                 'IsADirectoryError'),
                ('not JSON', lambda: task('broken', '{"owner": "hc:x#t1"'), 'JSONDecodeError'),
                ('not an object', lambda: task('listed', '[]'), 'AttributeError'),
                ('owner not a string', lambda: task('nulled', '{"owner": null}'), 'AttributeError')):
            with self.subTest(case=label):
                build()
                try:
                    self.assertEqual(same(label), ('refused', refusal))
                finally:
                    for leftover in ('linked', 'link-file', 'dir-file', 'broken', 'listed', 'nulled'):
                        path = world.v1 / leftover
                        if path.is_symlink():
                            path.unlink()
                        elif path.exists():
                            shutil.rmtree(path)
        self.assertEqual(same('cleaned'), ('spaces', ['space-t4t', 'space-t7a', 'space-t7b']))

    def test_t44_a_refused_group_names_group_reconcile(self):
        """The live t50 of 2026-12-08: anchor gone, so prune refuses inside prune_preconditions; the next step
        still names the recorded group for group-reconcile (brief-2 B1: inspect / group-reconcile)."""
        world = self.fresh()
        world.worker('t50', 'accepted', T4T, hc_state='finished', status=None)
        group = self.group(world)
        del world.hc.terminals[group['anchor']['pane']]
        row = world.row(T4T, 't50')
        self.assert_prune_blocked(world, 't50', 'retained anchor is absent')
        self.assertIn('group-reconcile --group-key %s --generation 1' % group['key'], row['next'])

    def test_t44_recurring_block_case_is_gate_blocked_prune(self):
        """The review's repro-recurring-block.sh shape: accepted task, finished t50, no creation receipt."""
        world = self.fresh()
        world.worker('t50', 'accepted', T4T, hc_state='finished', status=None, receipts=False)
        self.assert_prune_blocked(world, 't50', 'missing creation receipt or hash')
        self.assertEqual(world.report(T4T)['retire'], [])

    def test_t44_a_backend_that_cannot_be_read_blocks_every_candidate(self):
        for name in ('owner finished', 'document'):
            with self.subTest(failure=name):
                world = self.fresh()
                world.worker('t60', 'accepted', T4T)
                world.worker('t61', 'cancelled', T4T, status='idle')
                if name == 'owner finished':
                    world.hc.terminals['t4t'].update(state='finished', status=None)
                else:
                    world.hc.fail = 'connect'
                report = world.report(T4T)
                self.assertEqual(report['retire'], [])
                for address in ('t60', 't61'):
                    self.assertEqual(world.row(T4T, address)['class'], 'gate-blocked:prune')

    def test_t44_a_class_put_in_the_place_of_snapshot_hc_is_the_one_the_prune_check_uses(self):
        def stand_in(*_args):
            raise ValueError('the stand-in was asked')
        world = self.fresh()
        world.worker('t60', 'accepted', T4T)
        with patch.object(tasks, 'SnapshotHc', stand_in):
            self.assert_prune_blocked(world, 't60', 'the stand-in was asked')
        self.assertEqual(world.row(T4T, 't60')['class'], 'retire-now')

    def test_t44_the_prune_check_backend_refuses_every_write(self):
        world = self.fresh()
        world.worker('t60', 'accepted', T4T)
        with world.patched():
            backend = tasks.SnapshotHc(T4T, SESSION, {})
            for argv in (('kill', 't60'), ('rm', 't60'), ('run', '--json'), ('label', 't60', 'k=v'),
                         ('send', 't60', 'x')):
                with self.subTest(verb=argv[0]):
                    with self.assertRaises(ValueError):
                        backend.call(*argv)
        self.assertFalse([call for call in world.hc.calls if call[0] == 'hc' and call[1] not in ('server', 'ls', 'get')])

    def test_t44_retirable_names_no_refusal_of_its_own(self):
        """The refusals come from placement.py, which placement-prune runs too: tasks.py copies none of them."""
        source = (SCRIPTS / 'tasks_impl.py').read_text()
        for refusal in ('retained anchor is absent', 'controller group cannot be pruned', 'missing creation receipt',
                        'moved allocations are excluded', 'prune target differs'):
            self.assertNotIn(refusal, source)


class InventoryConsistencyTest(unittest.TestCase):
    """Review N3: retirable's own hc read fails closed on an incomplete or changing list."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='retirable-inventory-')
        self.addCleanup(tmp.cleanup)
        self.world = World(tmp.name)
        for address in ('t3j', 't4t'):
            self.world.controller(address)
        self.world.worker('t60', 'accepted', T4T)

    def broken(self, change):
        native = self.world.hc.native

        def answer(argv, env=None, raw=False, timeout=10):
            value = native(argv, env, raw, timeout)
            return change(list(argv), value)
        return answer

    def test_n3_incomplete_duplicate_or_changing_lists_raise(self):
        def hidden(argv, value):
            return dict(value, hidden_finished=1) if argv[1:3] == ['ls', '--all'] else value

        def duplicate(argv, value):
            if argv[1:3] == ['ls', '--all']:
                value['terminals'].append(dict(value['terminals'][-1]))
            return value

        def state(argv, value):
            return dict(value, state='finished') if argv[1:3] == ['get', '--json'] and argv[3] == 't60' else value

        def name(argv, value):
            return dict(value, name='cos-other') if argv[1:3] == ['get', '--json'] and argv[3] == 't60' else value

        for label, change, message in (('hidden finished', hidden, 'incomplete hc terminal list'),
                                       ('duplicate', duplicate, 'duplicate hc terminal address'),
                                       ('state', state, 'changed while it was listed'),
                                       ('name', name, 'changed while it was listed')):
            with self.subTest(label), self.world.patched(), patch.object(placement, 'native', self.broken(change)):
                with self.assertRaises(ValueError) as caught:
                    tasks.retirable(T4T, SESSION)
                self.assertIn(message, str(caught.exception))
        with self.world.patched(), patch.dict(os.environ, {'HC_SOCKET': '/tmp/other.sock'}):
            with self.assertRaises(ValueError) as caught:
                tasks.retirable(T4T, SESSION)
            self.assertIn('HC_SOCKET', str(caught.exception))
        self.assertEqual(self.world.row(T4T, 't60')['class'], 'retire-now')

    def test_n3_a_terminal_neither_live_nor_finished_is_ambiguous(self):
        for state in ('starting', 'exited', None):
            with self.subTest(state=state):
                self.world.hc.terminals['t60']['state'] = state
                row = self.world.row(T4T, 't60')
                self.assertEqual(row['class'], 'ambiguous')
                self.assertTrue(row['next'].startswith(tasks.INSPECT))


FAKE_HC_BINARY = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    world = json.load(open(os.environ["FAKE_HC_WORLD"]))
    args = sys.argv[1:]
    if os.environ.get("FAKE_HC_FAIL") and os.environ["FAKE_HC_FAIL"] in " ".join(args):
        sys.stderr.write(json.dumps({"error": {"kind": "transport", "message": "injected"}}))
        sys.exit(2)
    if args == ["server", "status", "--json"]:
        print(json.dumps({"core": {"id": world["core"]}}))
    elif args == ["ls", "--all", "--json"]:
        print(json.dumps(world["ls"]))
    elif args[:2] == ["get", "--json"] and args[2] in world["terminals"]:
        print(json.dumps(world["terminals"][args[2]]))
    elif args == ["connect", "--session", "default"]:
        for line in sys.stdin:
            request = json.loads(line)
            method, params = request["method"], request.get("params") or {}
            result = {"hello": lambda: {"core": {"id": world["core"]}},
                      "terminal.get": lambda: world["terminals"][params["terminal"]],
                      "doc.get": lambda: {"version": 7, "value": world["doc"]}}[method]()
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\\n")
            sys.stdout.flush()
    else:
        sys.exit(64)
''')


class RetirableCliTest(unittest.TestCase):
    """T17: `tasks.py retirable` as a process: read-only, lock-free, fails closed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='retirable-cli-')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.world = World(self.base)
        for address in ('t3j', 't4t'):
            self.world.controller(address)
        self.task = self.world.worker('t60', 'accepted', T4T)
        self.world.outside('t56', 't4t', outcome='accepted')
        dump = dict(core=CORE, terminals=self.world.hc.terminals, doc=self.world.hc.doc,
                    ls=self.world.hc.native(['hc', 'ls', '--all', '--json'], env={'HC_SESSION': SESSION}))
        (self.base / 'world.json').write_text(json.dumps(dump))
        bindir = self.base / 'bin'
        bindir.mkdir()
        (bindir / 'hc').write_text(FAKE_HC_BINARY)
        (bindir / 'hc').chmod(0o755)
        caller = self.base / 'caller-context.py'
        caller.write_text('import json\nprint(json.dumps({"verified": True, "owner": "%s", "server": "default", '
                          '"terminal_id": "t4t"}))\n' % T4T)
        self.env = dict(os.environ, HOME=str(self.world.home), FAKE_HC_WORLD=str(self.base / 'world.json'),
                        PATH=str(bindir) + os.pathsep + os.environ.get('PATH', ''), COS_CALLER_CONTEXT=str(caller),
                        COS_STATE_DIR=str(self.world.v1), PYTHONDONTWRITEBYTECODE='1')
        self.env.pop('HC_SOCKET', None)
        self.env.pop('FAKE_HC_FAIL', None)

    def run_cli(self, *extra, env=None):
        return subprocess.run([sys.executable, str(SCRIPTS / 'tasks.py'), 'retirable', '--owner', T4T,
                               '--hc-session', SESSION, *extra], env=env or self.env,
                              capture_output=True, text=True, timeout=60)

    def snapshot(self):
        return sorted((str(p.relative_to(self.world.home)), p.stat().st_size, p.stat().st_mtime_ns)
                      for p in self.world.home.rglob('*'))

    def test_t17_retirable_writes_nothing_and_opens_no_lock(self):
        before = self.snapshot()
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual({row['address']: row['class'] for row in report['terminals']},
                         {'t60': 'retire-now', 't56': 'retire-outside', 'ta1': 'anchor'})
        self.assertTrue(report['read_only'])
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.world.v1 / '.lock').exists())
        lock = self.world.v1 / '.lock'
        lock.write_text('')
        before = self.snapshot()
        with lock.open('a') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            started = self.run_cli()
            with self.world.patched(), patch.object(placement, '_helper_resolver', self.resolver(T4T)):
                single = tasks.retirable(T4T, SESSION, 't60')
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual([row['class'] for row in single['terminals']], ['retire-now'])
        self.assertEqual(self.snapshot(), before)

    def resolver(self, owner, calls=None, method='hc-foreground-ancestry'):
        """The managed caller-context helper (placement._helper_resolver), answering for owner."""
        def resolve(action):
            if calls is not None:
                calls.append(action)
            return dict(verified=True, owner=owner, server=SESSION, terminal_id=owner.rpartition('#')[2],
                        method=method)
        return resolve

    def test_t17_hc_error_fails_closed_with_no_candidates(self):
        for failing in ('ls', 'get', 'server'):
            with self.subTest(failing=failing):
                result = self.run_cli(env=dict(self.env, FAKE_HC_FAIL=failing))
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertIn('error', json.loads(result.stderr))

    def test_t17_address_mode_requires_the_verified_caller(self):
        for owner, method in (('hc:default#t4x', 'hc-foreground-ancestry'), (T4T, 'session-visual-challenge')):
            with self.subTest(owner=owner, method=method), self.world.patched(), \
                    patch.object(placement, '_helper_resolver', self.resolver(owner, method=method)):
                with self.assertRaises(ValueError):
                    tasks.retirable(T4T, SESSION, 't60')
        with self.world.patched(), patch.object(placement, '_helper_resolver', self.resolver(T4T)):
            with self.assertRaises(ValueError):
                tasks.retirable(T4T, SESSION, 't99')

    def test_t17_address_mode_refuses_a_substituted_proof_provider(self):
        """Review N4: COS_CALLER_CONTEXT may name any program, so --address refuses it, as resolve_helper_caller does."""
        result = self.run_cli('--address', 't60')
        self.assertEqual((result.returncode, result.stdout), (1, ''))
        self.assertIn('substituted proof provider', json.loads(result.stderr)['error'])
        calls = []
        with self.world.patched(), patch.object(placement, '_helper_resolver', self.resolver(T4T, calls)), \
                patch.dict(os.environ, {'COS_CALLER_CONTEXT': str(self.base / 'caller-context.py')}):
            with self.assertRaises(ValueError):
                tasks.retirable(T4T, SESSION, 't60')
        self.assertEqual(calls, [])
        listed = self.run_cli()
        self.assertEqual(listed.returncode, 0, listed.stderr)


if __name__ == '__main__':
    unittest.main()
