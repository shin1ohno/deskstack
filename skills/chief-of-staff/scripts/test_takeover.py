from test_quota import fixture_caller, legacy_new_args, waive_skills_gate
"""Exercise takeover.py against a private ledger and a fake caller-context helper."""

import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import placement
import takeover
import tasks
import test_worker_placement


SCRIPTS = Path(__file__).parent
OLD = "/socket#w9:p1"
NEW = "/socket#w7:p1"
FAKE_CALLER = """import json, os, sys
if os.environ.get("FAKE_CALLER_FAIL"):
    sys.exit("caller probe failed")
print(os.environ["FAKE_CALLER"])
"""
# What a copy of takeover.py beside a fake tasks.py needs: the ledger seam (M2) and, since M11, placement.py for
# the host-qualified owner ids (takeover.placement()) with procid.py, which placement.py imports. Copies run
# without PYTHONPATH (CI sets one to the scripts directory), so a module missing here fails the test instead of
# being found in the source tree.
# remote_store.py and its imports are there for a ledger whose service is authoritative (M9).
SKILL_COPY = ("takeover.py", "ledger_store.py", "placement.py", "procid.py", "remote_store.py", "ledger_client.py",
              "ledger_model.py", "ledger_core.py", "item_store.py", "lambda_handler.py", "sigv4.py", "aws_creds.py")


def copy_skill(directory):
    """SKILL_COPY in directory, with tomli/ for placement.py on a Python without tomllib."""
    for name in SKILL_COPY:
        (directory / name).write_text((SCRIPTS / name).read_text())
    shutil.copytree(SCRIPTS / "tomli", directory / "tomli", ignore=shutil.ignore_patterns("__pycache__"))


INJECTOR = """import os, pathlib, sys, time
if sys.argv[1] == "handoff":
    counter = pathlib.Path(os.environ["INJECT_COUNTER"])
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    if count == int(os.environ["INJECT_AT"]):
        mode = os.environ["INJECT_MODE"]
        if mode == "refuse":
            sys.exit('{"error": "injected refusal"}')
        if mode == "sleep":
            time.sleep(8)
        if mode == "garbage":
            print("not json")
            sys.exit(0)
os.execv(sys.executable, [sys.executable, os.environ["REAL_TASKS"], *sys.argv[1:]])
"""


from test_site import use_fixture_site  # noqa: E402  (personal host, legacy session, repository root)
use_fixture_site()


class HandoffSummaryTest(unittest.TestCase):
    def test_handoff_preserves_quota_and_policy_history_with_watches(self):
        episode = {'state': 'post_start_owner_pending', 'generation': 2,
                   'question': {'sha256': 'a'}, 'owner_grant': {'sha256': 'b'}}
        task = {'id': 'task', 'state': 'needs-user', 'attempts': [],
                'quota_episode': episode, 'policy_hold': {'generation': 3},
                'denied_operations': [{'operation_ref': 'op'}],
                'lineage': {'spent': 2}, 'workspace_receipt': {'sha256': 'c'}}
        result = takeover.summary(Path('/private'), task)
        for key in ('quota_episode', 'policy_hold', 'denied_operations', 'lineage', 'workspace_receipt'):
            self.assertEqual(result.get(key), task[key])
        self.assertNotIn('quota_selection', result)
        self.assertNotIn('origin', result)


class TakeoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        caller = Path(self.tmp.name) / "caller-context.py"
        caller.write_text(FAKE_CALLER, encoding="utf-8")
        self.state = Path(self.tmp.name) / "state"
        home = Path(self.tmp.name) / 'home'
        self.repo = home / 'Projects' / 'repo'
        self.repo.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        trust = '[projects.%s]\ntrust_level = "trusted"\n' % json.dumps(str(self.repo))
        for path in (home / '.codex/config.toml', home / '.agents/codex-homes/dev/config.toml'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(trust)
        self.env = dict(os.environ, HOME=str(home), COS_STATE_DIR=str(self.state),
                        COS_CALLER_CONTEXT=str(caller),
                        FAKE_CALLER=json.dumps({"verified": True, "socket": "/socket",
                                                "pane_id": "w7:p1"}))
        self.open = self.new_task("Running work")
        self.ledger("attempt", self.open, "--profile", "dev", "--kind", "codex",
                    "--model", "default", "--reason", "Task fit")
        self.ledger("bind", self.open, "--pane", "w9:p2")
        self.ledger("update", self.open, "--state", "running", "--note", "Started",
                    "--evidence", "Worker observed working")
        self.waiting = self.new_task("Needs the owner")
        self.ledger("update", self.waiting, "--state", "needs-user", "--note", "Budget exhausted",
                    "--evidence", "Attempt limit reached")
        self.unreported = self.accepted_task("Accepted, not yet reported")
        self.reported = self.accepted_task("Accepted and reported")
        self.ledger("reported", self.reported, "--note", "Delivered")

    def ledger(self, *args, ok=True):
        if args[0] == "new":
            args += ("--contract", "legacy",
                     "--linear-waiver", "Owner waived Linear for synthetic fixture")
            args += tuple(legacy_new_args(self.state, args[args.index('--owner') + 1]))
        if args[0] == 'attempt' and '--route' not in args and args[args.index('--kind') + 1] == 'codex':
            args += ('--route', 'herdr1')
        # Reservation proves the old controller; takeover itself runs as the new one.
        env = dict(self.env, COS_CALLER_CONTEXT=fixture_caller(self.tmp.name, OLD)) if args[0] == 'attempt' else self.env
        result = subprocess.run([sys.executable, str(SCRIPTS / "tasks.py"), *waive_skills_gate(args)], env=env,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def new_task(self, topic):
        return self.ledger("new", "--owner", OLD, "--topic", topic, "--cwd", str(self.repo),
                           "--scope", "Local edits only", "--acceptance", "Actual test passes")["task"]["id"]

    def accepted_task(self, topic):
        task = self.new_task(topic)
        self.ledger("attempt", task, "--profile", "dev", "--kind", "codex", "--model", "default",
                    "--reason", "Task fit")
        self.ledger("bind", task, "--pane", "w9:p3")
        for state in ("running", "reviewing", "accepted"):
            self.ledger("update", task, "--state", state, "--note", "Observed result",
                        "--evidence", "Actual test output")
        return task

    def takeover(self, *extra, ok=True, out=None):
        out = out or str(Path(self.tmp.name) / "out")
        result = subprocess.run([sys.executable, str(SCRIPTS / "takeover.py"), "--from", OLD,
                                 "--to", NEW, "--note", "Owner decision file decision.json",
                                 "--out", out, *extra],
                                env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        return json.loads(result.stdout if ok else result.stderr), Path(out)

    def owners(self):
        return {task: self.ledger("show", task)["task"]["owner"]
                for task in (self.open, self.waiting, self.unreported, self.reported)}

    def test_moves_only_unfinished_tasks_by_default(self):
        report, out = self.takeover()
        self.assertEqual((report["selected"], report["moved"]), (2, 2))
        self.assertEqual(report["states"], {"running": 1, "needs-user": 1})
        self.assertEqual(self.owners(), {self.open: NEW, self.waiting: NEW,
                                         self.unreported: OLD, self.reported: OLD})
        moved = json.loads(Path(report["moved_file"]).read_text())
        self.assertEqual(Path(report["moved_file"]).parent, out)
        running = next(item for item in moved if item["id"] == self.open)
        self.assertEqual((running["pane"], running["attempt"]), ("w9:p2", 1))
        self.assertEqual(running["envelope"], str(self.state.resolve() / self.open / "envelope-1.json"))
        receipts = json.loads(Path(report["receipts_file"]).read_text())
        self.assertEqual({item["id"] for item in receipts["moved"]}, {self.open, self.waiting})
        self.assertEqual((receipts["failure"], receipts["not_moved"]), (None, []))
        history = self.ledger("show", self.open)["task"]["history"][-1]
        self.assertEqual(history["handoff"], {"from": OLD, "to": NEW})
        self.assertIn("decision.json", history["note"])

    def test_report_pending_results_move_only_when_asked(self):
        report, _ = self.takeover("--include-report-pending")
        self.assertEqual(report["moved"], 3)
        self.assertEqual(self.owners()[self.unreported], NEW)
        self.assertEqual(self.owners()[self.reported], OLD)

    def test_dry_run_changes_nothing(self):
        before = self.owners()
        report, out = self.takeover("--dry-run")
        self.assertEqual((report["selected"], report["moved"]), (2, 0))
        self.assertEqual(self.owners(), before)
        self.assertTrue(Path(report["moved_file"]).name.startswith("moved-dry-run-"))
        self.assertIsNone(report["receipts_file"])
        self.assertEqual(list(out.glob("receipts-*.json")), [])

    def test_old_owner_cannot_mutate_after_takeover(self):
        self.takeover()
        refused = "mutation requires this task's verified controller owner"
        stale = self.ledger("update", self.open, "--owner", OLD, "--state", "reviewing",
                            "--note", "Stale controller", "--evidence", "Stale", ok=False)
        self.assertEqual(stale["error"], refused)
        back = self.ledger("handoff", self.open, "--owner", OLD, "--to", OLD,
                           "--note", "Stale controller", ok=False)
        self.assertEqual(back["error"], refused)
        self.ledger("update", self.open, "--owner", NEW, "--state", "reviewing",
                    "--note", "Envelope ready", "--evidence", "Worker wrote its envelope")

    def test_wrong_or_unverified_caller_moves_nothing(self):
        before = self.owners()
        self.env["FAKE_CALLER"] = json.dumps({"verified": True, "socket": "/socket", "pane_id": "w5:p1"})
        error, _ = self.takeover(ok=False)
        self.assertIn("is not --to", error["error"])
        self.env["FAKE_CALLER"] = json.dumps({"verified": False, "socket": "/socket", "pane_id": "w7:p1"})
        self.takeover(ok=False)
        self.env["FAKE_CALLER_FAIL"] = "1"
        self.takeover(ok=False)
        self.assertEqual(self.owners(), before)

    def test_hc_owner_from_caller_context(self):
        hc_owner = "hc:default#t7"
        # The hc helper answers with owner and terminal_id, without socket or pane_id.
        self.env["FAKE_CALLER"] = json.dumps({"verified": True, "owner": hc_owner,
                                              "terminal_id": "t7", "server": "default"})
        result = self.run_takeover("--from", OLD, "--to", hc_owner, "--note", "Owner decision",
                                   "--out", str(Path(self.tmp.name) / "hc"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["moved"], 2)
        self.assertEqual(self.owners()[self.open], hc_owner)
        self.assertEqual(self.owners()[self.waiting], hc_owner)
        wrong = self.run_takeover("--from", hc_owner, "--to", "hc:default#t9", "--note", "Owner decision")
        self.assertEqual(wrong.returncode, 1)
        self.assertIn("is not --to", json.loads(wrong.stderr)["error"])

    def run_takeover(self, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / "takeover.py"), *args],
                              env=self.env, text=True, capture_output=True, timeout=60)

    def test_same_owner_only_as_dry_run(self):
        self.env["FAKE_CALLER"] = json.dumps({"verified": True, "owner": OLD})
        same = ("--from", OLD, "--to", OLD, "--note", "Inventory",
                "--out", str(Path(self.tmp.name) / "same"))
        self.assertEqual(self.run_takeover(*same).returncode, 1)
        dry = self.run_takeover(*same, "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(json.loads(dry.stdout)["selected"], 2)

    def injected(self, mode):
        """Copy takeover.py beside a tasks.py wrapper that breaks the second handoff."""
        directory = Path(self.tmp.name) / f"inject-{mode}"
        directory.mkdir()
        copy_skill(directory)
        (directory / "tasks.py").write_text(INJECTOR)
        self.env.pop("PYTHONPATH", None)
        self.env.update(REAL_TASKS=str(SCRIPTS / "tasks.py"), INJECT_MODE=mode, INJECT_AT="2",
                        INJECT_COUNTER=str(directory / "count"))
        return directory / "takeover.py"

    def check_partial(self, mode):
        script = self.injected(mode)
        out = Path(self.tmp.name) / f"out-{mode}"
        args = ("--from", OLD, "--to", NEW, "--note", "Owner decision", "--out", str(out),
                "--include-report-pending", "--timeout", "3")
        failed = subprocess.run([sys.executable, str(script), *args], env=self.env, text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        report = json.loads(json.loads(failed.stderr)["error"])
        order = [item["id"] for item in json.loads(Path(report["moved_file"]).read_text())]
        receipts = json.loads(Path(report["receipts_file"]).read_text())
        self.assertEqual([item["id"] for item in receipts["moved"]], order[:1])
        self.assertEqual(receipts["failure"]["id"], order[1])
        self.assertEqual(receipts["not_moved"], order[1:])
        owners = {task: self.ledger("show", task)["task"]["owner"] for task in order}
        self.assertEqual(owners, {order[0]: NEW, order[1]: OLD, order[2]: OLD})
        return out, receipts

    def test_refusal_mid_run_keeps_receipts_and_stops(self):
        self.check_partial("refuse")

    def test_timeout_mid_run_keeps_receipts_and_stops(self):
        _, receipts = self.check_partial("sleep")
        self.assertIn("timed out", receipts["failure"]["error"])

    def test_unreadable_answer_mid_run_keeps_receipts_and_stops(self):
        _, receipts = self.check_partial("garbage")
        self.assertIn("no JSON", receipts["failure"]["error"])

    def test_rerun_after_failure_moves_the_rest_and_keeps_old_files(self):
        out, first = self.check_partial("refuse")
        before = {path.name: path.read_text() for path in out.glob("receipts-*.json")}
        self.env["INJECT_AT"] = "0"
        rerun = subprocess.run([sys.executable, str(SCRIPTS / "takeover.py"), "--from", OLD, "--to", NEW,
                                "--note", "Owner decision", "--out", str(out),
                                "--include-report-pending"],
                               env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertEqual(json.loads(rerun.stdout)["moved"], 2)
        after = {path.name: path.read_text() for path in out.glob("receipts-*.json")}
        self.assertEqual(len(after), 2)
        for name, text in before.items():
            self.assertEqual(after[name], text)
        self.assertEqual(self.owners()[self.unreported], NEW)
        self.assertIn(first["failure"]["id"], first["not_moved"])

    def test_blank_note_is_rejected(self):
        result = self.run_takeover("--from", OLD, "--to", NEW, "--note", "  ")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.owners()[self.open], OLD)

    def test_handoff_preserves_creator_receipts_and_lists_each_inherited_watch(self):
        import placement
        path = self.state/self.open/'task.json'
        task = json.loads(path.read_text())
        target = dict(route='herdr1', session='fixture', socket_or_core='/socket', machine_id=None)
        key = placement.group_key(OLD, target)
        members=[]
        for role, pane, allocation in [('worker','w9:p2','1'*32),('helper','w9:p4','2'*32)]:
            raw = self.state/self.open/'placement-1'/(allocation+'.json')
            raw.parent.mkdir(exist_ok=True)
            raw.write_text(json.dumps(dict(result=dict(tab=dict(tab_id='w9:t2'),
                root_pane=dict(pane_id=pane,workspace_id='w9',terminal_id='term-'+role)))))
            member = dict(role=role, task_id=self.open, attempt=1, group_key=key, generation=1,
                allocation_id=allocation, creator_owner=OLD, target=target, pane=pane,
                workspace_id='w9', tab_id='w9:t2', terminal_id='term-'+role,
                creation_receipt=str(raw), creation_sha256=hashlib.sha256(raw.read_bytes()).hexdigest())
            members.append(member)
        task['attempts'][0]['placement']=members[0]
        task['attempts'][0]['helpers']=[dict(pane='w9:p4',terminal_id='term-helper',kind='codex',
            agent='fixture-helper',placement=members[1])]
        path.write_text(json.dumps(task))
        placement.write_json(self.state/'worker-spaces.json',dict(version=1,groups={key:dict(
            key=key, creator_owner=OLD,supervisor_owner=OLD,target=target,generation=1,members=members)}))
        before={str(p):p.read_bytes() for p in self.state.glob('*/placement-1/*.json')}
        registry_before=(self.state/'worker-spaces.json').read_bytes()
        report,_=self.takeover('--dry-run')
        self.assertEqual((self.state/'worker-spaces.json').read_bytes(),registry_before)
        watches=[w for w in report['watches_to_arm'] if w['task_id']==self.open]
        self.assertEqual({w['pane'] for w in watches},{'w9:p2','w9:p4'})
        self.assertTrue(all(not w['armed'] and w['requires_identity_inventory'] for w in watches))
        self.assertTrue(all(w['creator_owner']==OLD and w['target']==target for w in watches))
        report,_=self.takeover()
        after=self.ledger('show',self.open)['task']
        self.assertEqual(after['attempts'],task['attempts'])
        group=placement.read_registry(self.state)['groups'][key]
        self.assertEqual(group['creator_owner'],OLD)
        self.assertEqual(group['supervisor_owner'],NEW)
        self.assertTrue(all(m['creator_owner']==OLD and m['supervisor_owner']==NEW for m in group['members']))
        self.assertEqual({str(p):p.read_bytes() for p in self.state.glob('*/placement-1/*.json')},before)
        moved=json.loads(Path(report['receipts_file']).read_text())['moved']
        own=next(item for item in moved if item['id']==self.open)
        self.assertEqual(own['placement'],members[0])
        self.assertEqual(len(own['watches']),2)


class HandedOffAgyObserveTest(unittest.TestCase):
    """Take over a started agy worker in the fake native world, then observe it as the new owner."""

    def started(self, route):
        # Composition, not inheritance: PlacementTest's own tests must not run again here.
        fixture = test_worker_placement.PlacementTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        if route == 'hc':
            world, task, _, _, transcript, _ = fixture._hc_agy_started(prompt='fixture prompt')
            world.terminals['t2'] = world.terminal('t2', {}, status={'state': 'working'})
            owner, proof = 'hc:fixture#t2', dict(terminal_id='t2')
        else:
            world, task, _, _ = fixture.agy_started()
            created = tasks.read_task(fixture.root, task)['attempts'][-1]['created_at']
            session = '63203c83-4313-414d-a39a-981ab955448c'
            native = fixture.home / '.gemini/antigravity-cli'
            transcript = native / 'brain' / session / '.system_generated/logs/transcript.jsonl'
            transcript.parent.mkdir(parents=True)
            transcript.write_text(''.join(json.dumps(row) + '\n' for row in (
                {'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE', 'created_at': created,
                 'content': '<USER_REQUEST>\nfixture prompt\n</USER_REQUEST>'},
                {'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
                 'created_at': '2099-01-01T00:00:00Z', 'model': 'gemini-4-hydrogen-medium'})))
            (native / 'cache').mkdir()
            (native / 'cache/conversation_metadata.json').write_text(json.dumps({'conversations': {
                session: {'summary': {'ID': session, 'WorkspaceURIs': None}}}}))
            # The controller pane stays first and the worker pane last, as the fixture expects.
            world.panes.insert(1, dict(world.panes[0], pane_id='w1:p2', terminal_id='successor'))
            world.geometry['w1:p2'] = (0, 0, 120, 40, False)
            owner, proof = '/fixture/socket#w1:p2', dict(pane_id='w1:p2', terminal_id='successor')
        return fixture, world, task, transcript, owner, proof

    def run_tasks(self, fixture, *argv):
        return tasks.run(tasks.parser().parse_args([str(arg) for arg in argv]), fixture.root)

    def take_over(self, fixture, world, owner, proof):
        source = fixture.owner
        args = takeover.parse(['--from', source, '--to', owner, '--note', 'Owner decision',
                               '--out', str(fixture.root / 'takeover')])
        with patch.object(takeover, 'caller_owner', return_value=owner), \
             patch.object(takeover, 'state_root', return_value=fixture.root), \
             patch.object(takeover, 'ledger', lambda timeout, *argv: self.run_tasks(fixture, *argv)):
            self.assertEqual(takeover.takeover(args)['moved'], 1)
        world.proof.update(proof, owner=owner)

    def handed_off(self, route):
        fixture, world, task, transcript, owner, proof = self.started(route)
        self.take_over(fixture, world, owner, proof)
        return fixture, world, task, transcript, owner

    def observe(self, fixture, task, owner, transcript):
        return self.run_tasks(fixture, 'observe', task, '--owner', owner, '--transcript', transcript,
                              '--launch-prompt', 'fixture prompt')

    def test_new_owner_observes_the_started_worker(self):
        for route in ('hc', 'herdr1'):
            with self.subTest(route=route):
                fixture, _, task, transcript, owner = self.handed_off(route)
                before = tasks.read_task(fixture.root, task)
                attempt = before['attempts'][-1]
                self.assertNotEqual(placement.owner_epoch(before), attempt['owner_epoch'])
                self.assertEqual(attempt['default_launch_plan']['owner_epoch'], attempt['owner_epoch'])
                self.assertNotIn('quota_selection', before)
                try:
                    result = self.observe(fixture, task, owner, transcript)
                except ValueError as error:
                    self.fail('handed-off agy observation was refused: ' + str(error))
                self.assertEqual(result['observed'], {'model': 'gemini-4-hydrogen-medium', 'effort': 'medium'})
                after = tasks.read_task(fixture.root, task)['attempts'][-1]
                self.assertEqual(after['observed_model'], 'gemini-4-hydrogen-medium')
                for key in ('owner_epoch', 'creator_owner', 'default_launch_plan'):
                    self.assertEqual(after[key], attempt[key])

    def test_second_handoff_still_proves_the_creator_epoch(self):
        fixture, world, task, transcript, owner = self.handed_off('hc')
        creator, fixture.owner = fixture.owner, owner
        # Returning to the creator is a new epoch, so the frozen one is still historical.
        self.take_over(fixture, world, creator, dict(terminal_id='t1'))
        saved = tasks.read_task(fixture.root, task)
        self.assertEqual(saved['owner'], saved['attempts'][-1]['creator_owner'])
        self.assertNotEqual(placement.owner_epoch(saved), saved['attempts'][-1]['owner_epoch'])
        try:
            self.assertIn('observed', self.observe(fixture, task, creator, transcript))
        except ValueError as error:
            self.fail('agy observation after a returned handoff was refused: ' + str(error))

    def test_handoff_does_not_relax_frozen_plan_or_creator(self):
        forged = 'f' * 64
        def forge_both(attempt, _):
            attempt['owner_epoch'] = attempt['default_launch_plan']['owner_epoch'] = forged
        cases = {
            'plan epoch': (lambda a, _: a['default_launch_plan'].update(owner_epoch=forged), 'frozen plan differs'),
            'plan rewritten to the new epoch': (
                lambda a, epoch: a['default_launch_plan'].update(owner_epoch=epoch), 'frozen plan differs'),
            'plan model': (lambda a, _: a['default_launch_plan'].update(model='gemini-4-hydrogen-high'),
                           'frozen plan differs'),
            'plan executable': (lambda a, _: a['default_launch_plan'].update(native_executable='/bin/false'),
                                'catalog or native executable changed'),
            'creator owner': (lambda a, _: a.update(creator_owner='/foreign#w1:p1'), 'not in the task handoff chain'),
        }
        # hc also binds attempt.owner_epoch in its intent receipt, so herdr1 isolates the chain check.
        cases['attempt and plan epoch'] = (forge_both, 'not in the task handoff chain')
        fixture, _, task, transcript, owner = self.handed_off('herdr1')
        pristine = json.dumps(tasks.read_task(fixture.root, task))
        for name, (change, reason) in cases.items():
            saved = json.loads(pristine)
            change(saved['attempts'][-1], placement.owner_epoch(saved))
            tasks.save_task(fixture.root, saved)
            with self.subTest(case=name), self.assertRaisesRegex(ValueError, reason):
                self.observe(fixture, task, owner, transcript)
            self.assertIsNone(tasks.read_task(fixture.root, task)['attempts'][-1]['observed_model'])

    def test_launch_and_dispatch_still_require_the_current_epoch(self):
        fixture, _, task, _, owner = self.handed_off('herdr1')
        saved = tasks.read_task(fixture.root, task)
        attempt = saved['attempts'][-1]
        # Handoff dropped the selection, so launch-command stops before it reaches the frozen plan.
        with self.assertRaisesRegex(ValueError, 'registered selection source is missing or foreign'):
            self.run_tasks(fixture, 'launch-command', task, '--owner', owner, '--prompt', 'fixture prompt')
        args = type('Args', (), {'hc_session': None, 'kind': None,
                                 'launch_file': attempt['placement']['launch_binding']['path']})()
        with self.assertRaisesRegex(ValueError, 'frozen plan differs'):
            placement.launch_recipe(fixture.root, saved, attempt, args)
        with self.assertRaisesRegex(ValueError, 'frozen plan differs'):
            placement.recheck_dispatch(fixture.root, saved, attempt, args)

    def test_handed_off_start_does_not_authorize_a_new_selection(self):
        fixture, world, task, _, owner, proof = self.started('herdr1')
        def execution():
            return tasks.lineage_zero_execution(fixture.root, tasks.read_task(fixture.root, task),
                                                allow_started_attempt=1)
        self.assertTrue(execution().get('authorized_only'))
        self.take_over(fixture, world, owner, proof)
        saved = tasks.read_task(fixture.root, task)
        self.assertTrue(placement.verify_started_attempt(fixture.root, saved, saved['attempts'][-1]))
        self.assertFalse(execution().get('authorized_only'))

    def test_missing_selection_without_handoff_is_still_refused(self):
        for route, reason in (('hc', 'hc native executable identity changed'),
                              ('herdr1', 'native foreground executable differs')):
            fixture, _, task, transcript, _, _ = self.started(route)
            saved = tasks.read_task(fixture.root, task)
            saved.pop('quota_selection')
            tasks.save_task(fixture.root, saved)
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, reason):
                self.observe(fixture, task, fixture.owner, transcript)

    def test_takeover_moves_reserved_unstarted_hc_task_in_ambiguous_group(self):
        fixture = test_worker_placement.PlacementTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        context = fixture.reserved_hc_in_ambiguous_group()
        task, member = context['task'], context['member']
        old_owner, new_owner = fixture.owner, 'hc:fixture#t7x'
        registry_before = (fixture.root / 'worker-spaces.json').read_bytes()

        dry_args = takeover.parse(['--from', old_owner, '--to', new_owner, '--note', 'Owner decision',
                                   '--out', str(fixture.root / 'takeover-dry'), '--dry-run'])
        with patch.object(takeover, 'caller_owner', return_value=new_owner), \
             patch.object(takeover, 'state_root', return_value=fixture.root), \
             patch.object(takeover, 'ledger', lambda timeout, *argv: self.run_tasks(fixture, *argv)):
            dry_report = takeover.takeover(dry_args)
        self.assertEqual(dry_report['selected'], 1)
        self.assertEqual(dry_report['watches_to_arm'], [])
        self.assertEqual(tasks.read_task(fixture.root, task)['owner'], old_owner)

        run_args = takeover.parse(['--from', old_owner, '--to', new_owner, '--note', 'Owner decision',
                                   '--out', str(fixture.root / 'takeover-run')])
        with patch.object(takeover, 'caller_owner', return_value=new_owner), \
             patch.object(takeover, 'state_root', return_value=fixture.root), \
             patch.object(takeover, 'ledger', lambda timeout, *argv: self.run_tasks(fixture, *argv)):
            try:
                report = takeover.takeover(run_args)
            except (takeover.Refused, ValueError) as error:
                self.fail('takeover of reserved unstarted hc task was refused: ' + str(error))
        self.assertEqual(report['moved'], 1)
        self.assertIsNone(report['failure'])
        self.assertEqual(report['watches_to_arm'], [])
        moved = tasks.read_task(fixture.root, task)
        self.assertEqual(moved['owner'], new_owner)
        self.assertEqual(moved['attempts'][-1]['placement'], member)
        self.assertEqual((fixture.root / 'worker-spaces.json').read_bytes(), registry_before)
        receipts = json.loads(Path(report['receipts_file']).read_text())
        self.assertEqual(len(receipts['moved']), 1)
        self.assertEqual(receipts['moved'][0]['id'], task)
        self.assertEqual(receipts['moved'][0]['watches'], [])
        self.assertEqual(receipts['not_moved'], [])


OLD_HC, NEW_HC = "hc:default#t45", "hc:default#t3j"
RETIRABLE_WRAPPER = """import json, os, sys
if sys.argv[1] == "retirable":
    with open(os.environ["RETIRABLE_LOG"], "a") as log:
        log.write(json.dumps(sys.argv[1:]) + "\\n")
    print(open(os.environ["FAKE_RETIRABLE"]).read())
    sys.exit(0)
os.execv(sys.executable, [sys.executable, os.environ["REAL_TASKS"], *sys.argv[1:]])
"""
OWNER_HC = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["HC_LOG"], "a") as log:
    log.write(json.dumps([os.environ.get("HC_SESSION")] + sys.argv[1:]) + "\\n")
state = os.environ["FAKE_OWNER_STATE"]
if sys.argv[1:3] != ["get", "--json"] or state == "error":
    sys.stderr.write(json.dumps({"error": {"kind": "transport", "message": "injected"}}))
    sys.exit(2)
if state == "absent":
    sys.stderr.write(json.dumps({"error": {"kind": "not_found", "message": "terminal not found"}}))
    sys.exit(1)
print(json.dumps({"address": sys.argv[3], "state": state, "name": None}))
"""


class RetirementDueTakeoverTest(unittest.TestCase):
    """T28-T30: --include-retirement-due adopts a dead hc owner's due workers (plan 87a217115737471b)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.state = self.base / "state"
        home = self.base / "home"
        self.repo = home / "Projects" / "repo"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        skill, bindir = self.base / "skill", self.base / "bin"
        skill.mkdir()
        bindir.mkdir()
        copy_skill(skill)
        (skill / "tasks.py").write_text(RETIRABLE_WRAPPER)
        (bindir / "hc").write_text(OWNER_HC)
        (bindir / "hc").chmod(0o755)
        self.script = skill / "takeover.py"
        self.env = dict(os.environ, HOME=str(home), COS_STATE_DIR=str(self.state),
                        COS_CALLER_CONTEXT=fixture_caller(self.base, NEW_HC), REAL_TASKS=str(SCRIPTS / "tasks.py"),
                        FAKE_RETIRABLE=str(self.base / "retirable.json"), RETIRABLE_LOG=str(self.base / "retirable.log"),
                        HC_LOG=str(self.base / "hc.log"), FAKE_OWNER_STATE="absent",
                        PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""))
        self.env.pop("HC_SOCKET", None)
        self.env.pop("PYTHONPATH", None)   # see SKILL_COPY
        self.open = self.new_task("Still running")
        self.due = self.terminal_task("Accepted and reported, worker due")
        self.blocked = self.terminal_task("Accepted and reported, gate blocked")
        self.elsewhere = self.terminal_task("Accepted and reported, worker of another root")
        self.idle = self.terminal_task("Accepted and reported, no worker")
        self.stranger = self.terminal_task("Accepted and reported, worker of another dead owner")
        root = str(self.state.resolve())
        row = dict(**{"class": "orphan"}, owner=OLD_HC, owner_state="absent", gate="pass", root=root)
        (self.base / "retirable.json").write_text(json.dumps({"terminals": [
            dict(row, address="t4r", task_id=self.due),
            dict(row, address="t4s", task_id=self.blocked, gate="observe"),
            dict(row, address="t4u", task_id=self.elsewhere, root=str(self.base / "other-root")),
            dict(row, **{"class": "foreign"}, address="t4z", task_id=self.idle, owner_state="live"),
            dict(row, address="t4v", task_id=self.stranger, owner="hc:default#t46"),
        ]}))

    def ledger(self, *args):
        if args[0] == "new":
            args += ("--contract", "legacy", "--linear-waiver", "Owner waived Linear for synthetic fixture")
            args += tuple(legacy_new_args(self.state, OLD_HC))
        result = subprocess.run([sys.executable, str(SCRIPTS / "tasks.py"), *args], env=self.env,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def new_task(self, topic):
        return self.ledger("new", "--owner", OLD_HC, "--topic", topic, "--cwd", str(self.repo),
                           "--scope", "Local edits only", "--acceptance", "Actual test passes")["task"]["id"]

    def terminal_task(self, topic):
        """An accepted, reported task; the fixture writes the state its worker reached."""
        task_id = self.new_task(topic)
        path = self.state / task_id / "task.json"
        task = json.loads(path.read_text())
        task.update(state="accepted", report_pending=False)
        path.write_text(json.dumps(task))
        return task_id

    def owners(self):
        return {task: self.ledger("show", task)["task"]["owner"]
                for task in (self.open, self.due, self.blocked, self.elsewhere, self.idle, self.stranger)}

    def takeover(self, *extra):
        result = subprocess.run([sys.executable, str(self.script), "--from", OLD_HC, "--to", NEW_HC,
                                 "--note", "Owner decision file decision.json",
                                 "--out", str(self.base / "out"), *extra],
                                env=self.env, text=True, capture_output=True, timeout=120)
        return result

    def lines(self, name):
        path = self.base / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_t28_moves_terminal_tasks_whose_worker_is_due_from_an_absent_owner(self):
        for owner_state in ("absent", "finished"):
            with self.subTest(owner_state=owner_state):
                self.env["FAKE_OWNER_STATE"] = owner_state
                dry = self.takeover("--include-retirement-due", "--dry-run")
                self.assertEqual(dry.returncode, 0, dry.stderr)
                report = json.loads(dry.stdout)
                self.assertEqual(report["selected"], 2)
                self.assertEqual(report["retirement_due"], [self.due])
        result = self.takeover("--include-retirement-due")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["moved"], 2)
        self.assertEqual(self.owners(), {self.open: NEW_HC, self.due: NEW_HC, self.blocked: OLD_HC,
                                         self.elsewhere: OLD_HC, self.idle: OLD_HC, self.stranger: OLD_HC})
        self.assertEqual(self.lines("retirable.log")[-1],
                         ["retirable", "--owner", NEW_HC, "--hc-session", "default"])
        self.assertEqual(self.lines("hc.log")[-1], ["default", "get", "--json", "t45"])

    def test_t29_a_live_owner_terminal_is_refused_and_nothing_moves(self):
        before = self.owners()
        for owner_state in ("live", "error"):
            with self.subTest(owner_state=owner_state):
                self.env["FAKE_OWNER_STATE"] = owner_state
                for extra in (("--dry-run",), ()):
                    result = self.takeover("--include-retirement-due", *extra)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    error = json.loads(result.stderr)["error"]
                    self.assertIn("t45", error)
                    if owner_state == "live":
                        self.assertIn("is live", error)
        self.assertEqual(self.owners(), before)
        self.assertEqual(self.lines("retirable.log"), [])
        self.env["FAKE_OWNER_STATE"] = "absent"
        herdr1 = subprocess.run([sys.executable, str(self.script), "--from", OLD, "--to", NEW_HC, "--note", "x",
                                 "--include-retirement-due", "--dry-run"],
                                env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(herdr1.returncode, 1)
        self.assertIn("hc owner", json.loads(herdr1.stderr)["error"])
        # Review N3: --from and --to in two hc namespaces is refused even for a verified caller.
        other = "hc:other#t3j"
        (self.base / "other-caller").mkdir()
        env = dict(self.env, COS_CALLER_CONTEXT=fixture_caller(self.base / "other-caller", other))
        split = subprocess.run([sys.executable, str(self.script), "--from", OLD_HC, "--to", other, "--note", "x",
                                "--include-retirement-due", "--dry-run"],
                               env=env, text=True, capture_output=True, timeout=60)
        self.assertEqual(split.returncode, 1, split.stdout)
        self.assertIn("one namespace", json.loads(split.stderr)["error"])
        self.assertEqual(self.owners(), before)

    def test_t31_the_skill_copy_loads_placement_from_itself(self):
        # since M11 takeover.py loads placement.py (placement()); a copy without it failed t28-t30 as
        # soon as PYTHONPATH did not name the source tree. The module must come from the copy, not from SCRIPTS.
        probe = ("import importlib.util, sys\n"
                 "spec = importlib.util.spec_from_file_location('takeover', sys.argv[1])\n"
                 "module = importlib.util.module_from_spec(spec)\n"
                 "spec.loader.exec_module(module)\n"
                 "print(module.placement().__file__)\n")
        result = subprocess.run([sys.executable, "-c", probe, str(self.script)], cwd=self.base, env=self.env,
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).resolve(), (self.script.parent / "placement.py").resolve())

    def test_t30_without_the_flag_terminal_tasks_stay(self):
        result = self.takeover()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["moved"], 1)
        self.assertEqual(self.owners(), {self.open: NEW_HC, self.due: OLD_HC, self.blocked: OLD_HC,
                                         self.elsewhere: OLD_HC, self.idle: OLD_HC, self.stranger: OLD_HC})
        self.assertEqual((self.lines("retirable.log"), self.lines("hc.log")), ([], []))



# ---------------------------------------------------------------------------------------------------------
# M11: cross-host handoff through the ledger service (remote-inproc: lambda_handler over SQLite, SigV4-signed
# requests answered in this process), host-qualified owner ids, and the credentials_expired path.

import contextlib  # noqa: E402
import io  # noqa: E402
import socket  # noqa: E402
import uuid  # noqa: E402

import ledger_client  # noqa: E402
import ledger_model  # noqa: E402

ACCOUNT = ledger_client.INPROC_ACCOUNT
URLS = {name: "https://" + name[0] * 32 + ".lambda-url.ap-northeast-1.on.aws/" for name in ("control", "read", "work")}
ROLES = {name: f"arn:aws:iam::{ACCOUNT}:role/cos-ledger-{name}" for name in ("controller", "reader", "worker")}
DEV = "hc:default#t4x"              # lab-dev's controller: unqualified, owned by the legacy session lab-dev
NEO = "mac.neo#1"                   # a host-qualified controller id of the mac.neo session (bare form)
NEO_LOCAL = "hc:default#t1"         # what the caller-context helper resolves on neo
NEO_CALLER = "mac.neo/" + NEO_LOCAL  # the verified caller's ledger id on neo (placement.proof_owner)
SIBLING = "hc:default#t9"           # another controller of lab-dev's session, beside DEV
# This build runs no service-authoritative backend (ledger_client.BACKENDS is files and dual), and takeover.py
# refuses a --via-service move on both (M11 review N1). The move tests simulate the post-M9 personal backend
# (design 4.4: "dynamodb") by adding it to BACKENDS; the N1 tests run the real files and dual configs.
SERVICE_BACKEND = "dynamodb"


def arn(session):
    return f"arn:aws:sts::{ACCOUNT}:assumed-role/cos-ledger-controller/{session}"


class CrossHostServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        for patcher in (patch.object(ledger_client, "BACKENDS", ledger_client.BACKENDS + (SERVICE_BACKEND,)),
                        patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("HC_SOCKET", None)   # owner_terminal_state refuses the override
        fakebin = self.base / "bin"
        fakebin.mkdir()
        (fakebin / "hc").write_text(OWNER_HC)
        (fakebin / "hc").chmod(0o755)
        self.hc_log = self.base / "hc.log"
        self.hc_env = {"DESKSTACK_SITE_DIR": os.environ["DESKSTACK_SITE_DIR"], "PATH": f"{fakebin}{os.pathsep}{os.environ.get('PATH', '')}", "HC_LOG": str(self.hc_log),
                       "FAKE_OWNER_STATE": "live"}
        self.service = self.base / "service.sqlite3"
        self.hosts = {}
        for host, session, local, extra in (("dev", "lab-dev", DEV, {}),
                                            ("neo", "mac.neo", NEO_LOCAL, {"owner_host": "mac.neo"}),
                                            ("mini", "mac.mini", NEO_LOCAL, {"owner_host": "mac.mini"})):
            home = self.base / host
            (home / "state").mkdir(parents=True)
            config = {"schema": 1, "boundary": "personal", "backend": SERVICE_BACKEND, "region": "ap-northeast-1",
                      "urls": URLS, "roles": ROLES, "source_profile": "test", "session_name": session,
                      "transport": "inproc", "inproc_store": str(self.service), "cross_host": True, **extra}
            (home / "config.json").write_text(json.dumps(config))
            caller = home / "caller-context.py"
            caller.write_text("print(" + repr(json.dumps({"verified": True, "owner": local})) + ")\n")
            self.hosts[host] = {"session": session, "home": home, "config": config, "caller": caller}
        self.ssh = []
        real_run = subprocess.run

        def recording_run(argv, *args, **kwargs):
            self.ssh.append(argv) if Path(str(argv[0])).name in ("ssh", "scp", "mosh") else None
            return real_run(argv, *args, **kwargs)
        patcher = patch.object(takeover.subprocess, "run", recording_run)
        patcher.start()
        self.addCleanup(patcher.stop)

    @contextlib.contextmanager
    def on(self, host, **config):
        """Run as `host`: its ledger client config, caller, state and service session."""
        h = self.hosts[host]
        if config:
            (h["home"] / "config.json").write_text(json.dumps({**h["config"], **config}))
        env = {"DESKSTACK_SITE_DIR": os.environ["DESKSTACK_SITE_DIR"], "HOME": str(h["home"]), "COS_LEDGER_CONFIG": str(h["home"] / "config.json"),
               "COS_CALLER_CONTEXT": str(h["caller"]), "COS_STATE_DIR": str(h["home"] / "state"),
               "COS_LEDGER_STATE": str(h["home"] / "ledger-state"), **self.hc_env}
        with patch.dict(os.environ, env), patch.object(ledger_client, "INPROC_CALLER", arn(h["session"])):
            yield
        if config:
            (h["home"] / "config.json").write_text(json.dumps(h["config"]))

    def run_takeover(self, host, *argv, **config):
        out, err = io.StringIO(), io.StringIO()
        with self.on(host, **config), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = takeover.main(list(argv))
        text = out.getvalue() if code == 0 else err.getvalue()
        return code, json.loads(text)

    def remote(self, host):
        with self.on(host):
            remote = ledger_client.open_inproc(self.hosts[host]["config"])
        session = self.hosts[host]["session"]

        class Bound:   # every call made with the host's own session
            def __getattr__(_self, name):
                method = getattr(remote, name)

                def call(*args, **kwargs):
                    with patch.object(ledger_client, "INPROC_CALLER", arn(session)):
                        return method(*args, **kwargs)
                return call
        return Bound()

    def new_task(self, host, owner, topic):
        remote = self.remote(host)
        epoch = remote.claim_lease(owner, holder="fixture")
        task_id = uuid.uuid4().hex[:16]
        remote.submit({"type": "new", "task_id": task_id, "request_id": "fx-" + uuid.uuid4().hex,
                       "actor": owner, "lease_epoch": epoch,
                       "payload": {"topic": topic, "cwd": "/tmp", "scope": "s", "acceptance": ["a"]}})
        return task_id

    def owner_of(self, task_id):
        return self.remote("dev").head(task_id)["owner"]

    def live(self, owner):
        return sorted(item["task"] for item in self.remote("dev").call("read", "live", owner=owner))

    def test_a_mac_task_is_listed_and_moved_to_pro_dev_and_back_with_no_ssh(self):
        tasks_ = sorted([self.new_task("neo", NEO_CALLER, "neo work 1"), self.new_task("neo", NEO_CALLER, "neo work 2")])
        code, lease = self.run_takeover("dev", "--via-service", "--claim-lease", "--to", DEV)
        self.assertEqual((code, lease["claimed"], lease["session"]), (0, DEV, "lab-dev"), lease)
        # lab-dev lists neo's tasks through the read function.
        code, listed = self.run_takeover("dev", "--via-service", "--from", NEO_CALLER, "--to", DEV, "--note", "n",
                                         "--dry-run")
        self.assertEqual((code, listed["selected"]), (0, 2), listed)
        self.assertEqual(sorted(item["id"] for item in json.loads(Path(listed["moved_file"]).read_text())), tasks_)
        # neo pushes them to lab-dev's controller (a controller of the mac.neo session is the caller).
        code, pushed = self.run_takeover("neo", "--via-service", "--from", NEO_CALLER, "--to", DEV,
                                         "--note", "M11 fixture: neo hands to lab-dev", "--pace", "0")
        self.assertEqual((code, pushed["moved"], pushed["session"]), (0, 2, "mac.neo"), pushed)
        self.assertEqual({t: self.owner_of(t) for t in tasks_}, {t: DEV for t in tasks_})
        self.assertEqual((self.live(DEV), self.live(NEO_CALLER)), (tasks_, []))
        receipts = json.loads(Path(pushed["receipts_file"]).read_text())
        self.assertEqual((receipts["failure"], receipts["not_moved"], receipts["to"]), (None, [], DEV))
        # ... and lab-dev pushes them back to neo's controller.
        code, back = self.run_takeover("dev", "--via-service", "--from", DEV, "--to", NEO_CALLER,
                                       "--note", "M11 fixture: back to neo", "--pace", "0")
        self.assertEqual((code, back["moved"]), (0, 2), back)
        self.assertEqual((self.live(NEO_CALLER), self.live(DEV)), (tasks_, []))
        for task_id in tasks_:
            history = self.remote("neo").task(task_id)["history"]
            self.assertEqual([h["handoff"] for h in history if "handoff" in h],
                             [{"from": NEO_CALLER, "to": DEV}, {"from": DEV, "to": NEO_CALLER}])
        self.assertEqual(self.ssh, [])
        self.assertFalse(self.hc_log.exists())   # caller == --from on both pushes: no liveness probe

    def test_pull_from_another_host_is_refused_by_takeover_and_by_the_service(self):
        task_id = self.new_task("neo", NEO, "neo work")
        self.run_takeover("dev", "--via-service", "--claim-lease", "--to", DEV)
        code, refused = self.run_takeover("dev", "--via-service", "--from", NEO, "--to", DEV, "--note", "pull")
        self.assertEqual(code, 1)
        self.assertIn("pull is not supported", refused["error"])
        self.assertIn("mac.neo", refused["error"])
        self.assertEqual(self.owner_of(task_id), NEO)
        # Not only takeover.py: the control function refuses lab-dev's session acting as neo's controller.
        with self.assertRaises(ledger_client.Forbidden):
            self.remote("dev").submit({"type": "handoff", "task_id": task_id, "request_id": "pull-1",
                                       "actor": NEO, "lease_epoch": 1, "payload": {"to": DEV, "note": "pull"}})
        with self.assertRaises(ledger_client.Forbidden):
            self.remote("mini").claim_lease(NEO, holder="mini posing as neo")
        self.assertEqual(self.owner_of(task_id), NEO)

    def test_owner_ids_of_two_hosts_never_collide(self):
        # The same local id on lab-dev and on neo is two controllers: DEV and mac.neo/hc:default#t4x.
        same_local = "hc:default#t4x"
        (self.hosts["neo"]["caller"]).write_text(
            "print(" + repr(json.dumps({"verified": True, "owner": same_local})) + ")\n")
        neo_id = "mac.neo/" + same_local
        code, dev_lease = self.run_takeover("dev", "--via-service", "--claim-lease", "--to", DEV)
        self.assertEqual(code, 0, dev_lease)
        code, refused = self.run_takeover("neo", "--via-service", "--claim-lease", "--to", same_local)
        self.assertEqual(code, 1)
        self.assertIn("is not --to", refused["error"])   # neo's caller is the qualified id
        code, neo_lease = self.run_takeover("neo", "--via-service", "--claim-lease", "--to", neo_id)
        self.assertEqual((code, neo_lease["claimed"], neo_lease["epoch"]), (0, neo_id, 1), neo_lease)
        dev_task, neo_task = self.new_task("dev", DEV, "dev work"), self.new_task("neo", neo_id, "neo work")
        self.assertEqual((self.live(DEV), self.live(neo_id)), ([dev_task], [neo_task]))
        # neo's session can never write as the unqualified id, which is lab-dev's.
        with self.assertRaises(ledger_client.Forbidden):
            self.remote("neo").claim_lease(same_local, holder="neo posing as lab-dev")
        self.assertNotEqual(ledger_model.lease_key(DEV), ledger_model.lease_key(neo_id))
        self.assertNotEqual(ledger_model.pane_key(DEV, "t9"), ledger_model.pane_key(neo_id, "t9"))

    def test_a_caller_outside_this_hosts_session_is_refused(self):
        # A personal host whose session is not lab-dev and that has no owner_host: its unqualified caller id
        # belongs to lab-dev's session in the service, so it may neither list nor move as this host.
        task_id = self.new_task("neo", NEO, "neo work")
        code, refused = self.run_takeover("dev", "--via-service", "--from", NEO, "--to", DEV, "--note", "n",
                                          "--dry-run", session_name="lxc-x")
        self.assertEqual(code, 1)
        self.assertIn("is not a controller of this host's session lxc-x", refused["error"])
        self.assertEqual(self.owner_of(task_id), NEO)

    def test_service_mode_is_off_without_cross_host_and_lists_nothing(self):
        task_id = self.new_task("neo", NEO, "neo work")
        code, refused = self.run_takeover("neo", "--via-service", "--from", NEO, "--to", DEV, "--note", "n",
                                          cross_host=None)
        self.assertEqual(code, 1)
        self.assertIn('"cross_host": true', refused["error"])
        self.assertEqual(self.owner_of(task_id), NEO)

    def test_a_target_without_a_service_lease_stops_the_run_with_receipts(self):
        first, second = self.new_task("neo", NEO_CALLER, "one"), self.new_task("neo", NEO_CALLER, "two")
        code, failed = self.run_takeover("neo", "--via-service", "--from", NEO_CALLER, "--to", DEV, "--note", "n",
                                         "--pace", "0")
        self.assertEqual(code, 1)
        report = json.loads(failed["error"])
        self.assertEqual(report["moved"], 0)
        self.assertIn("holds no lease", report["failure"]["error"])
        receipts = json.loads(Path(report["receipts_file"]).read_text())
        self.assertEqual(sorted(receipts["not_moved"]), sorted([first, second]))
        self.assertEqual((self.owner_of(first), self.owner_of(second)), (NEO_CALLER, NEO_CALLER))

    # --- M11 review N1: no service move while the files ledger is authoritative -------------------------

    def test_n1_a_move_is_refused_on_a_files_or_dual_backend_and_nothing_moves(self):
        task_id = self.new_task("neo", NEO_CALLER, "neo work")
        code, lease = self.run_takeover("dev", "--via-service", "--claim-lease", "--to", DEV)
        self.assertEqual(code, 0, lease)
        for backend in ("files", "dual"):
            with self.subTest(backend=backend):
                out = self.base / f"out-{backend}"
                code, refused = self.run_takeover("neo", "--via-service", "--from", NEO_CALLER, "--to", DEV,
                                                  "--note", "n", "--pace", "0", "--out", str(out), backend=backend)
                self.assertEqual(code, 1, refused)
                self.assertIn(f'backend is "{backend}"', refused["error"])
                self.assertIn("split ownership", refused["error"])
                self.assertEqual(self.owner_of(task_id), NEO_CALLER)
                self.assertEqual(self.live(DEV), [])
                self.assertFalse(out.exists())   # refused before any file or request: no receipts to read
        # The negative control: the same push on a service-authoritative backend moves the task.
        code, pushed = self.run_takeover("neo", "--via-service", "--from", NEO_CALLER, "--to", DEV, "--note", "n",
                                         "--pace", "0")
        self.assertEqual((code, pushed["moved"]), (0, 1), pushed)
        self.assertEqual(self.owner_of(task_id), DEV)

    def test_n1_dry_run_and_claim_lease_stay_available_on_a_dual_backend(self):
        task_id = self.new_task("neo", NEO_CALLER, "neo work")
        code, listed = self.run_takeover("dev", "--via-service", "--from", NEO_CALLER, "--to", DEV, "--note", "n",
                                         "--dry-run", backend="dual")
        self.assertEqual((code, listed["selected"]), (0, 1), listed)
        code, lease = self.run_takeover("dev", "--via-service", "--claim-lease", "--to", DEV, backend="dual")
        self.assertEqual((code, lease["claimed"]), (0, DEV), lease)
        self.assertEqual(self.owner_of(task_id), NEO_CALLER)

    # --- M11 review N2: a caller pushes only its own tasks, or a sibling's whose terminal is not live -----

    def test_n2_a_live_siblings_tasks_are_refused_for_a_caller_that_is_not_from(self):
        task_id = self.new_task("dev", SIBLING, "sibling work")
        self.run_takeover("neo", "--via-service", "--claim-lease", "--to", NEO_CALLER)
        sibling_epoch = self.remote("dev").claim_lease(SIBLING, holder="sibling renews")
        code, refused = self.run_takeover("dev", "--via-service", "--from", SIBLING, "--to", NEO_CALLER,
                                          "--note", "n", "--pace", "0", "--out", str(self.base / "out"))
        self.assertEqual(code, 1, refused)
        self.assertIn(f"is not --from {SIBLING}", refused["error"])
        self.assertIn("t9 is live", refused["error"])
        self.assertEqual(self.owner_of(task_id), SIBLING)
        self.assertFalse((self.base / "out").exists())
        # The sibling's lease was not superseded: a renewal that expects its own epoch is accepted (it raises
        # Conflict lease_superseded once anyone else has claimed the lease since).
        self.assertEqual(self.remote("dev").claim_lease(SIBLING, holder="sibling", expected_epoch=sibling_epoch),
                         sibling_epoch + 1)
        self.assertEqual([json.loads(line) for line in self.hc_log.read_text().splitlines()],
                         [["default", "get", "--json", "t9"]])

    def test_n2_a_finished_or_absent_siblings_tasks_move_and_the_caller_as_from_needs_no_probe(self):
        for state in ("finished", "absent"):
            with self.subTest(state=state):
                task_id = self.new_task("dev", SIBLING, f"sibling work {state}")
                self.run_takeover("neo", "--via-service", "--claim-lease", "--to", NEO_CALLER)
                self.hc_env["FAKE_OWNER_STATE"] = state
                code, pushed = self.run_takeover("dev", "--via-service", "--from", SIBLING, "--to", NEO_CALLER,
                                                 "--note", "n", "--pace", "0")
                self.assertEqual((code, pushed["moved"]), (0, 1), pushed)
                self.assertEqual(self.owner_of(task_id), NEO_CALLER)
        self.hc_env["FAKE_OWNER_STATE"] = "live"
        self.hc_log.unlink()
        own = self.new_task("dev", DEV, "dev work")
        code, pushed = self.run_takeover("dev", "--via-service", "--from", DEV, "--to", NEO_CALLER,
                                         "--note", "n", "--pace", "0")
        self.assertEqual((code, pushed["moved"]), (0, 1), pushed)
        self.assertEqual(self.owner_of(own), NEO_CALLER)
        self.assertFalse(self.hc_log.exists())

    def test_n2_a_sibling_without_an_hc_terminal_or_an_unreachable_probe_is_refused(self):
        herdr_owner = "/socket#w1:p1"
        herdr_task = self.new_task("dev", herdr_owner, "herdr1 sibling work")
        self.run_takeover("neo", "--via-service", "--claim-lease", "--to", NEO_CALLER)
        code, refused = self.run_takeover("dev", "--via-service", "--from", herdr_owner, "--to", NEO_CALLER,
                                          "--note", "n", "--pace", "0")
        self.assertEqual(code, 1, refused)
        self.assertIn("not an hc owner whose terminal can be checked", refused["error"])
        self.assertEqual(self.owner_of(herdr_task), herdr_owner)
        hc_task = self.new_task("dev", SIBLING, "sibling work")
        self.hc_env["FAKE_OWNER_STATE"] = "error"
        code, refused = self.run_takeover("dev", "--via-service", "--from", SIBLING, "--to", NEO_CALLER,
                                          "--note", "n", "--pace", "0")
        self.assertEqual(code, 1, refused)
        self.assertIn("hc get t9 failed", refused["error"])
        self.assertEqual(self.owner_of(hc_task), SIBLING)

    # --- a substituted caller program proves nothing to this host's ledger, nor to its service ---

    def as_the_account_of(self, host):
        """Make host's home the home of the account, so its config and state/ are this host's own."""
        h = self.hosts[host]
        config = h["home"] / ".config" / "cos-ledger" / "config.json"
        config.parent.mkdir(parents=True)
        config.symlink_to(h["home"] / "config.json")
        account = type("Account", (), {"pw_dir": str(h["home"])})
        patcher = patch.object(takeover.placement().pwd, "getpwuid", lambda uid: account)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_substituted_caller_claims_no_lease_and_moves_nothing_through_the_hosts_service(self):
        task_id = self.new_task("neo", NEO_CALLER, "neo work")
        self.as_the_account_of("neo")
        for argv in (["--claim-lease", "--to", NEO_CALLER],
                     ["--from", NEO_CALLER, "--to", DEV, "--note", "n"]):
            with self.subTest(argv=argv):
                code, refused = self.run_takeover("neo", "--via-service", *argv)
                self.assertEqual(code, 1, refused)
                self.assertIn("COS_CALLER_CONTEXT", refused["error"])
        self.assertEqual(self.owner_of(task_id), NEO_CALLER)

    def test_a_substituted_caller_takes_nothing_over_in_the_hosts_ledger(self):
        self.as_the_account_of("dev")
        code, refused = self.run_takeover("dev", "--from", SIBLING, "--to", DEV, "--note", "n",
                                          ledger_root=str(self.hosts["dev"]["home"] / "state"))
        self.assertEqual(code, 1, refused)
        self.assertIn("COS_CALLER_CONTEXT", refused["error"])
        self.assertEqual(list((self.hosts["dev"]["home"] / "state").glob("takeover-*")), [])

    # --- INPROC_CALLER: the inproc caller is the configured session, as RoleSession makes it ----------------

    def test_inproc_caller_is_the_configured_session_without_a_patch(self):
        for host in ("dev", "neo"):
            config = self.hosts[host]["config"]
            self.assertEqual(ledger_client.inproc_caller(config), arn(self.hosts[host]["session"]))
        # No INPROC_CALLER patch: neo's config acts as mac.neo, so it holds its own controller's lease and the
        # service refuses it lab-dev's unqualified ids; lab-dev's config acts as lab-dev and the other way round.
        with patch.dict(os.environ, {"COS_LEDGER_CONFIG": str(self.hosts["neo"]["home"] / "config.json")}):
            neo = ledger_client.open_inproc(self.hosts["neo"]["config"])
            dev = ledger_client.open_inproc(self.hosts["dev"]["config"])
        self.assertEqual(neo.claim_lease(NEO_CALLER, holder="neo itself"), 1)
        self.assertEqual(dev.claim_lease(DEV, holder="lab-dev itself"), 1)
        with self.assertRaises(ledger_client.Forbidden):
            neo.claim_lease(DEV, holder="neo posing as lab-dev")
        with self.assertRaises(ledger_client.Forbidden):
            dev.claim_lease(NEO_CALLER, holder="lab-dev posing as neo")
        # A pinned INPROC_CALLER still wins (the patch the other tests use), and a config without a session
        # cannot call, as remote_config refuses it.
        with patch.object(ledger_client, "INPROC_CALLER", arn("lab-dev")):
            self.assertEqual(ledger_client.inproc_caller(self.hosts["neo"]["config"]), arn("lab-dev"))
        with self.assertRaises(ledger_client.model.Unavailable):
            ledger_client.inproc_caller({**self.hosts["neo"]["config"], "session_name": None})


class CredentialsExpiredTest(unittest.TestCase):
    """An expired base session (`aws login` lasts 12 h; all of mini's were expired when probed) stops a
    cross-host run before any request leaves the host, with the re-login hint (design 9.6, 12)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.state = base / "ledger-state"
        (self.state / "creds").mkdir(parents=True, mode=0o700)
        # The role session cached by an earlier run, expired an hour ago.
        (self.state / "creds" / "controller.json").write_text(json.dumps({
            "role": ROLES["controller"], "session": "mac.neo", "expires": time.time() - 3600,
            "access_key": "ASIA" + "EXAMPLE" * 2, "secret_key": "expired-fixture", "session_token": "expired"}))
        config = {"schema": 1, "boundary": "personal", "backend": SERVICE_BACKEND, "region": "ap-northeast-1",
                  "urls": URLS, "roles": ROLES, "source_profile": "default", "session_name": "mac.neo",
                  "owner_host": "mac.neo", "cross_host": True}
        (base / "config.json").write_text(json.dumps(config))
        (base / "caller.py").write_text(
            "print(" + repr(json.dumps({"verified": True, "owner": NEO_LOCAL})) + ")\n")
        fakebin = base / "bin"
        fakebin.mkdir()
        self.calls = base / "aws-calls.log"
        # What the AWS CLI prints for an expired `aws login` session (exit 255).
        (fakebin / "aws").write_text(
            "#!/bin/sh\n"
            f"echo \"$*\" >> {self.calls}\n"
            "echo 'Error when retrieving token from sso: Token has expired and refresh failed. "
            "Your session has expired. Please reauthenticate using aws login.' >&2\n"
            "exit 255\n")
        (fakebin / "aws").chmod(0o755)
        self.env = {"DESKSTACK_SITE_DIR": os.environ["DESKSTACK_SITE_DIR"], "HOME": str(base), "COS_LEDGER_CONFIG": str(base / "config.json"),
                    "COS_CALLER_CONTEXT": str(base / "caller.py"), "COS_STATE_DIR": str(base / "state"),
                    "COS_LEDGER_STATE": str(self.state), "PATH": f"{fakebin}:{os.environ['PATH']}"}
        self.connects = []
        self.lookups = []
        real_connect = socket.socket.connect

        def no_network(sock, address):
            self.connects.append(address)
            raise OSError("network disabled in CredentialsExpiredTest")

        def no_lookup(host, port, *args, **kwargs):
            # A name lookup leaves the host too: resolve nothing and hand connect a documentation
            # address (RFC 5737), so a run that gets this far still stops at no_network.
            self.lookups.append((host, port))
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2." "1", port))]
        for patcher in (patch.object(socket, "getaddrinfo", no_lookup),
                        patch.object(socket.socket, "connect", no_network),
                        patch.object(ledger_client, "BACKENDS", ledger_client.BACKENDS + (SERVICE_BACKEND,))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.real_connect = real_connect

    def run_takeover(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.env), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = takeover.main(list(argv))
        return code, json.loads(out.getvalue() if code == 0 else err.getvalue())

    def test_an_expired_session_is_credentials_expired_with_the_relogin_hint_and_nothing_leaves(self):
        for argv in (["--from", NEO, "--to", DEV, "--note", "n", "--dry-run"],
                     ["--from", NEO_CALLER, "--to", DEV, "--note", "n"],
                     ["--claim-lease", "--to", NEO_CALLER]):
            with self.subTest(argv=argv):
                code, refused = self.run_takeover("--via-service", *argv)
                self.assertEqual(code, 1, refused)
                self.assertIn("credentials_expired", refused["error"])
                self.assertIn("aws login", refused["error"])
                self.assertNotIn("expired-fixture", refused["error"])
        # The base profile was asked (the `aws login` profile "default"), and no request left the host.
        self.assertEqual(self.calls.read_text().split("\n")[0],
                         "configure export-credentials --profile default --format process")
        self.assertEqual(self.connects, [])
        self.assertEqual(self.lookups, [])
        self.assertFalse(any((Path(self.env["COS_STATE_DIR"])).glob("takeover-*/receipts-*")))

    def test_negative_control_a_fresh_session_gets_past_the_credentials(self):
        # Same fixture with the cached session still valid: the run then fails on the (disabled) network,
        # not on credentials, so the test above is about the expiry and nothing else.
        record = json.loads((self.state / "creds" / "controller.json").read_text())
        record["expires"] = time.time() + 3600
        (self.state / "creds" / "controller.json").write_text(json.dumps(record))
        code, refused = self.run_takeover("--via-service", "--from", NEO, "--to", DEV, "--note", "n", "--dry-run")
        self.assertEqual(code, 1, refused)
        self.assertNotIn("credentials_expired", refused["error"])
        self.assertIn("network", refused["error"])
        self.assertFalse(self.calls.exists())
        # It got as far as the (patched) resolver and connect, so nothing reached a real one.
        self.assertTrue(self.lookups)
        self.assertEqual(self.connects, [("192.0.2." "1", port) for _, port in self.lookups])


if __name__ == "__main__":
    unittest.main()
