#!/usr/bin/env python3
"""Remove one lifecycle guard at a time; require its named test to fail on an assertion.

Usage: python3 test_mutate_pane_lifecycle.py --output /absolute/private/evidence [--jobs 3]
Gives every mutant a copy of cookbooks/claude-code and runs the one test of test_pane_lifecycle.py that its row names.
Never operates on a real ledger or Herdr server.
"""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import difflib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from test_mutate_ledger_invariants import killed
from test_mutate_worker_placement import _link_or_copy, setup_root

SCRIPTS = 'cookbooks/claude-code/files/skills/chief-of-staff/scripts'
CASE = 'test_pane_lifecycle.LifecycleTest.'
GUARDS = 'test_policy_guards.LifecycleGuardTest.'

# (review gate, function, expression to disable, its test: a method of CASE or a full name). A name in front of
# the function is its module, tasks_impl when there is none.
GATES = [
    ('M01', 'closable', 'task.get("owner", "").rpartition("#")[0] != socket', 'test_each_independent_inventory_gate'),
    ('M02', 'closable', 'pane_id in controllers', 'test_each_independent_inventory_gate'),
    ('M03', 'closable', 'pane_id == caller', 'test_each_independent_inventory_gate'),
    ('M04', 'closable', 'agent.get("name") != record["agent"]', 'test_positive_and_each_gate_mutation'),
    ('M05', 'closable', '("socket: " + socket) not in status.splitlines()', 'test_inventory_failure_and_wrong_socket_fail_closed'),
    ('M06', 'closable', 'caller not in panes', 'test_inventory_failure_and_wrong_socket_fail_closed'),
    ('M07', 'closable', 'not re.fullmatch(pane_pattern, owner.rpartition("#")[2])', 'test_positive_and_each_gate_mutation'),
    ('M08', 'closable', 'pane["pane_id"] in panes', 'test_each_independent_inventory_gate'),
    ('M09', 'run', 'attempt.get("resume_session") and attempt["resume_session"] != session', 'test_resume_snapshot_new_pane_and_identity_guards'),
    ('M10', 'run', 'args.launch_options is not None and options != previous.get("launch_options", [])', GUARDS + 'test_a_resumed_worker_keeps_its_recorded_launch_options'),
    ('M11', 'run', 'previous_profile is not None and previous_profile != args.profile', 'test_resume_snapshot_new_pane_and_identity_guards'),
    ('M12', 'run', 'model_matches(args.model, previous.get("observed_model")) and previous.get("observed_effort") == args.effort', 'test_hc_path_resume_guards_and_unknown_profile'),
    ('M13', 'run', 'task["state"] == "needs-user" and not re.fullmatch(UUID, session or "")', 'test_hc_path_resume_guards_and_unknown_profile'),
    ('M14', 'run', 'args.pane == task["owner"].rpartition("#")[2] or args.pane == attempt.get("pane")', 'test_helper_cannot_claim_existing_pane_or_controller'),
    ('M15-terminal', 'closable', 'pane.get("terminal_id") != terminal_id', 'test_each_independent_inventory_gate'),
    ('M15-status', 'closable', 'pane.get("agent_status") not in {"idle", "done"}', 'test_each_independent_inventory_gate'),
    ('M15-kind', 'closable', 'pane.get("agent") != record.get("kind")', 'test_each_independent_inventory_gate'),
    ('M16-terminal', 'closable', 'agent.get("terminal_id") != terminal_id', 'test_each_independent_inventory_gate'),
    ('M16-status', 'closable', 'agent.get("agent_status") not in {"idle", "done"}', 'test_each_independent_inventory_gate'),
    ('M16-kind', 'closable', 'agent.get("agent") != record.get("kind")', 'test_each_independent_inventory_gate'),
    ('M17', 'run', 'previous.get("launch_plan")', 'test_resume_snapshot_new_pane_and_identity_guards'),
    ('M18', 'run', 'args.kind != "shell" and not args.agent_name', 'test_helper_cannot_claim_existing_pane_or_controller'),
    ('M19', 'closable', 'task["state"] == "reviewing" and not task.get("envelope_receipt")', 'test_positive_and_each_gate_mutation'),
    ('M20', 'closable', 'attempt.get("route", "herdr") not in {"herdr", "herdr1"}', 'test_positive_and_each_gate_mutation'),
    ('M21', 'closable', 'not task.get("worker_settled")', 'test_missing_observation_and_supervision_pause'),
    ('M22', 'closable', 'owner != args.owner and owner.rpartition("#")[2] in panes', 'test_orphan_is_absent_owner_not_idle_owner'),
    ('M23', 'closable', 'task.get("state") not in {"reviewing", "needs-user", "accepted", "cancelled"}', 'test_positive_and_each_gate_mutation'),
    ('M24', 'closable', 'record is not attempt and not record.get("creation_receipt")', 'test_helper_cannot_claim_existing_pane_or_controller'),
    ('M25', 'run', 'not helper or not helper.get("creation_receipt") or helper["terminal_id"] != args.terminal_id', 'test_helper_cannot_claim_existing_pane_or_controller'),
    ('M26', 'run', 'attempt.get("route") == "hc"', 'test_hc_path_resume_guards_and_unknown_profile'),
    ('X12-terminal-missing', 'closable', 'not terminal_id', 'test_missing_live_terminal_cannot_be_adopted'),
    ('X15-needsuser-reset', 'run', 'args.state == "needs-user"', 'test_every_needs_user_entry_requires_fresh_settle'),
    ('X18-helperopen-socket', 'placement:native_identity', '("socket: " + target["socket_or_core"]) not in status.splitlines()', GUARDS + 'test_the_identity_of_a_worker_is_read_from_the_recorded_server_only'),
    ('X19-helperopen-state', 'run', 'not args.owner or task["state"] not in {"starting", "running"} or not task["attempts"]', 'test_helper_open_and_settle_require_correct_state_and_socket'),
    ('X22-settle-state', 'run', 'task["state"] not in {"needs-user", "cancelled"}', 'test_helper_open_and_settle_require_correct_state_and_socket'),
    ('X23-launch-harness', 'run', 'plan.get("harness") != attempt["kind"]', 'test_plan_validation_at_reservation_and_launch'),
    ('X24-launch-ready', 'run', 'not plan.get("launch_ready")', 'test_plan_validation_at_reservation_and_launch'),
    ('X16-attempt-pop-settled', 'run', 'task.pop("worker_settled", None)', 'test_new_attempt_discards_previous_settle'),
    ('E03-read-only-lock', 'main', 'args.command == "closable" and not args.adopt', 'test_read_only_cli_never_creates_or_changes_lock'),
    ('N1-budget-reset', 'run', 'args.state == "retry" and lineage_snapshot(root, task)["spent"] >= task["max_attempts"]', 'test_every_needs_user_entry_requires_fresh_settle'),
    ('N3-plan-harness', 'run', 'launch.get("harness") != args.kind', 'test_plan_validation_at_reservation_and_launch'),
    ('N3-plan-ready', 'run', 'not launch.get("launch_ready")', 'test_plan_validation_at_reservation_and_launch'),
]


def mutated(source, gate):
    name, function, expression, _ = gate
    function=function.rsplit(':',1)[-1]
    tree = ast.parse(source)
    wanted = ast.parse(expression, mode='eval').body
    target = ast.dump(wanted, include_attributes=False)
    count = 0
    class Replace(ast.NodeTransformer):
        def visit_Expr(self, node):
            nonlocal count
            if name == "X16-attempt-pop-settled" and ast.dump(node.value, include_attributes=False) == target:
                count += 1
                return ast.copy_location(ast.Pass(), node)
            return self.generic_visit(node)

        def visit(self, node):
            nonlocal count
            if name == 'M17':
                # Change only snapshot inheritance, not profile derivation.
                if (isinstance(node, ast.Assign) and len(node.targets) == 1
                        and ast.unparse(node.targets[0]) == "attempt['launch_plan']"
                        and ast.dump(node.value, include_attributes=False) == target):
                    count += 1
                    node.value = ast.parse('json.loads(Path(previous["plan"]).read_text())', mode='eval').body
                    return node
                return super().visit(node)
            if (name != 'X16-attempt-pop-settled' and type(node) is type(wanted)   # dumping every node is slow
                    and ast.dump(node, include_attributes=False) == target):
                count += 1
                if name == 'M26' and count == 1:
                    return node   # the agy branch, which test_mutate_quota_agy.py mutates (agy_hc_launch_path)
                replacement = ast.Constant(name == 'M12')
                return ast.copy_location(replacement, node)
            return super().visit(node)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == function:
            Replace().visit(node)
    expected = 2 if name == 'M26' else 1
    if count != expected:
        raise ValueError(f'{name}: expected {expected} expression matches, found {count}')
    return ast.unparse(ast.fix_missing_locations(tree))+'\n'


def test_of(gate):
    return gate[3] if '.' in gate[3] else CASE + gate[3]


def module_of(gate):
    return 'placement.py' if gate[1].startswith('placement:') else 'tasks_impl.py'


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--output', required=True, type=Path)
    cli.add_argument('--jobs', type=int, choices=range(1,4), default=1)
    args=cli.parse_args()
    repo=setup_root(__file__)
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    template=args.output/'_template'
    shutil.copytree(repo/'cookbooks/claude-code', template/'cookbooks/claude-code',
                    ignore=shutil.ignore_patterns('__pycache__'))
    def execute(name, tests, gate=None):
        """(exit status, output) of these tests in a copy of the template, with the gate removed."""
        directory=args.output/name
        shutil.copytree(template,directory/'repo',copy_function=_link_or_copy)
        scripts=directory/'repo'/SCRIPTS
        if gate:
            target=scripts/module_of(gate)
            original=target.read_text()
            code=mutated(original,gate)
            target.unlink()   # a hard link to the template: replace it, never write through it
            target.write_text(code)
            (directory/'mutation.diff').write_text(''.join(difflib.unified_diff(
                original.splitlines(True),code.splitlines(True),fromfile=target.name,tofile=name)))
        env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',COS_STATE_DIR=str(directory/'unused-state'))
        result=subprocess.run([sys.executable,'-m','unittest','-v',*tests],cwd=scripts,env=env,
                              capture_output=True,text=True,timeout=600)
        output=result.stdout+result.stderr
        (directory/'output.txt').write_text(output)
        return result.returncode, output
    code, _=execute('baseline',sorted({test_of(gate) for gate in GATES}))
    if code: raise RuntimeError('baseline failed; see %s' % (args.output/'baseline/output.txt'))
    def check(gate):
        test=test_of(gate)
        try:
            code, output=execute(gate[0],[test],gate)
        except (ValueError,subprocess.TimeoutExpired) as error:
            return dict(gate=gate[0],test=test,killed=False,invalid=str(error))
        return dict(gate=gate[0],test=test,killed=killed(code,output,[test]),exit_code=code)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results=list(pool.map(check,GATES))
    (args.output/'summary.json').write_text(json.dumps(results,indent=2)+'\n')
    for result in results: print(result['gate'], 'KILLED' if result['killed'] else 'SURVIVED/INVALID')
    return 0 if all(result['killed'] for result in results) else 1

if __name__ == '__main__': sys.exit(main())
