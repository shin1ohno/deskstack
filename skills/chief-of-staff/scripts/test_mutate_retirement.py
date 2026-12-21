#!/usr/bin/env python3
"""Disable one worker-retirement guard per private copy; require its named test to fail.

Usage: python3 test_mutate_retirement.py --output /absolute/new/directory [--gate N01] [--jobs 2]

Rows N01-N14 follow plan 87a217115737471b section 7: each removes one guard of
`tasks.py retirable`, `retire-worker.sh`, `takeover.py --include-retirement-due`
or the retirement Stop hook, in a copy of cookbooks/claude-code, and runs the one
test that must catch it. Rows N15-N30 add the gates review e11d7ad4783b4811
named (N3) and the attempt-2 gates: the prune check retirable shares with
placement-prune (B1), the inspect step (N1), the hc ls pre-filter (N2), the
substituted proof provider (N4) and the literal owner key (N7). A row counts as killed only when that test FAILS on an
assertion (no error, import failure or timeout). The shared retirement gate's own
rows (P01-P07) live in test_mutate_worker_placement.py. Fixtures and fake hc only:
nothing here reads or changes a real terminal or ledger.
"""
import argparse
import concurrent.futures
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from test_mutate_worker_placement import _link_or_copy, mutate

RETIRABLE = 'test_retirable.RetirableClassTest.'
RETIRE = 'test_retire_worker.RetireWorkerTest.'
HOOK = 'test_watch.HookSuiteTest.test_retirement_hook'
SCRIPT = 'retire-worker.sh'
RUBY_HOOK = 'cookbooks/claude-code/files/hooks/warn-cos-retirement-due.rb'
RUBY_HELPER = 'cookbooks/claude-code/files/hooks/cos-watch-status.rb'
PRUNE = 'test_retirable.RetirablePruneTest.'
INVENTORY = 'test_retirable.InventoryConsistencyTest.'
CLI = 'test_retirable.RetirableCliTest.'
TAKEOVER = 'test_takeover.RetirementDueTakeoverTest.'
GATES = []


def gate(identifier, function, expression, test, replacement='False', module='tasks_impl.py'):
    GATES.append(dict(id=identifier, function=function, expression=expression, replacement=replacement,
                      module=module, test=test))


def text_gate(identifier, module, old, new, test):
    GATES.append(dict(id=identifier, function='text', module=module, old=old, replacement=new, test=test))


gate('N01a-status-classify', 'classify_terminal', 'terminal.get("state") == "live" and status not in SETTLED_STATUSES',
     RETIRABLE + 'test_t05_working_blocked_unknown_or_no_status_is_working_and_never_retired')
text_gate('N01b-status-fresh', SCRIPT, '(data.get("state") == "live" and status in ("done", "idle"))',
          '(data.get("state") == "live")',
          RETIRE + 'test_t21_status_or_identity_change_after_the_check_is_refused_before_kill')
gate('N02-owner', 'classify_terminal', 'task.get("owner") != caller',
     RETIRABLE + 'test_t06_worker_of_another_live_controller_is_foreign')
gate('N03a-owner-absent', 'classify_terminal', 'same_core and row["owner_state"] != "live"',
     RETIRABLE + 'test_t07_worker_of_a_finished_or_absent_owner_is_orphan_with_the_takeover_command')
gate('N03b-owner-same-core', 'classify_terminal', 'theirs[0] == session',
     RETIRABLE + 'test_t08_owner_on_another_core_or_namespace_is_never_orphan', 'True')
gate('N04-anchor', 'classify_terminal', 'name.startswith("cos-anchor-") or labels.get("cos.role") == "anchor"',
     RETIRABLE + 'test_t09_anchor_is_never_listed_for_retirement')
gate('N05a-keep', 'classify_terminal', 'terminal.get("keep") is not False',
     RETIRABLE + 'test_t10_owner_own_terminals_are_not_cos_and_not_listed')
gate('N05b-cos-name', 'classify_terminal', 'not name.startswith("cos-")',
     RETIRABLE + 'test_t10_owner_own_terminals_are_not_cos_and_not_listed')
gate('N06a-identity-classify', 'classify_terminal',
     'not same_allocation(terminal, attempt, member, root, task.get("id"), session, core)',
     RETIRABLE + 'test_t11_identity_mismatch_is_ambiguous')
text_gate('N06b-identity-fresh', SCRIPT,
          'data.get("created_ms") != int(created) or data.get("name") != name or data.get("keep") is True', 'False',
          RETIRE + 'test_t21_status_or_identity_change_after_the_check_is_refused_before_kill')
text_gate('N06c-task-id', SCRIPT, 'mode == "ledger" and row.get("task_id") != task', 'False',
          RETIRE + 'test_t19_retirable_ambiguous_or_another_task_refuses_before_kill')
gate('N07-gate-T12', 'classify_terminal', 'retirement_reason(task, matches)',
     RETIRABLE + 'test_t12_starting_with_unknown_start_is_gate_blocked_naming_recover_start', 'None')
gate('N07-gate-T13', 'classify_terminal', 'retirement_reason(task, matches)',
     RETIRABLE + 'test_t13_reviewing_unobserved_is_gate_blocked_naming_observe', 'None')
gate('N08a-parent-classify', 'classify_terminal', 'parent == mine[1]',
     RETIRABLE + 'test_t15_outside_ledger_workers_need_parent_outcome_and_no_allocation', 'True')
text_gate('N08b-parent-fresh', SCRIPT, 'data.get("parent") != owner_address', 'False',
          RETIRE + 'test_t24_outside_of_another_parent_is_refused')
gate('N09a-outcome-classify', 'classify_terminal', 'labels.get("cos.outcome") in OUTSIDE_OUTCOMES',
     RETIRABLE + 'test_t15_outside_ledger_workers_need_parent_outcome_and_no_allocation', 'True')
gate('N09a-outcome-hook-T40', 'classify_terminal', 'labels.get("cos.outcome") in OUTSIDE_OUTCOMES', HOOK, 'True')
text_gate('N09b-outcome-fresh', SCRIPT, 'labels.get("cos.outcome") not in ("accepted", "cancelled")', 'False',
          RETIRE + 'test_t23_outside_without_an_outcome_label_is_refused')
gate('N10a-labels-classify', 'classify_terminal', 'any((key in labels for key in OUTSIDE_FORBIDDEN_LABELS))',
     RETIRABLE + 'test_t15_outside_ledger_workers_need_parent_outcome_and_no_allocation')
text_gate('N10b-labels-fresh', SCRIPT, 'any(key in labels for key in ("cos.allocation", "herdr.tab", "cos.role"))',
          'False', RETIRE + 'test_t25_outside_with_an_allocation_tab_or_role_label_is_refused')
text_gate('N11-class-before-kill', SCRIPT, 'if row.get("class") not in allowed:', 'if False:',
          RETIRE + 'test_t20_foreign_working_or_gate_blocked_is_refused_before_any_change')
text_gate('N12-hook-policy', RUBY_HOOK,
          'LEDGER_CLASSES.include?(row["class"]) && BLOCKING_TASK_STATES.include?(row["task_state"])',
          'LEDGER_CLASSES.include?(row["class"])', HOOK)
gate('N13-takeover-owner-live', 'retirement_due', "state == 'live'",
     'test_takeover.RetirementDueTakeoverTest.test_t29_a_live_owner_terminal_is_refused_and_nothing_moves',
     module='takeover.py')
gate('N14-root-allow-list', 'allowed_root', 'base in resolved.parents',
     RETIRABLE + 'test_t14_worker_root_is_read_from_its_argv_within_the_allow_list', 'True')
# Review N3: gates of attempt 1 that had no mutant.
gate('N15-address-proof', 'retirable',
     'placement.proof_owner(proof) != owner or proof.get("server", session) != session '
     'or str(proof.get("terminal_id", mine[1])) != mine[1]',
     CLI + 'test_t17_address_mode_requires_the_verified_caller')
gate('N16a-hidden-finished', 'hc_inventory', 'listed.get("hidden_finished") != 0',
     INVENTORY + 'test_n3_incomplete_duplicate_or_changing_lists_raise')
gate('N16b-duplicate', 'hc_inventory', 'key in states',
     INVENTORY + 'test_n3_incomplete_duplicate_or_changing_lists_raise')
gate('N16c-ls-get-state', 'hc_inventory', 'detail.get("state") != states[key]',
     INVENTORY + 'test_n3_incomplete_duplicate_or_changing_lists_raise')
gate('N16d-ls-get-name', 'hc_inventory', 'detail.get("name") != names[key]',
     INVENTORY + 'test_n3_incomplete_duplicate_or_changing_lists_raise')
gate('N16e-hc-socket', 'hc_inventory', '"HC_SOCKET" in os.environ',
     INVENTORY + 'test_n3_incomplete_duplicate_or_changing_lists_raise')
gate('N17-state-ambiguous', 'classify_terminal', 'terminal.get("state") not in ("live", "finished")',
     INVENTORY + 'test_n3_a_terminal_neither_live_nor_finished_is_ambiguous')
gate('N18a-takeover-namespace', 'retirement_due', 'found.group(1) != mine.group(1)',
     TAKEOVER + 'test_t29_a_live_owner_terminal_is_refused_and_nothing_moves', module='takeover.py')
gate('N18b-takeover-gate-pass', 'retirement_due', 'row.get("gate") == "pass"',
     TAKEOVER + 'test_t28_moves_terminal_tasks_whose_worker_is_due_from_an_absent_owner', 'True', module='takeover.py')
gate('N18c-takeover-root', 'retirement_due', 'Path(row["root"]).resolve() == root',
     TAKEOVER + 'test_t28_moves_terminal_tasks_whose_worker_is_due_from_an_absent_owner', 'True', module='takeover.py')
gate('N18d-takeover-owner', 'retirement_due', 'row.get("owner") == source',
     TAKEOVER + 'test_t28_moves_terminal_tasks_whose_worker_is_due_from_an_absent_owner', 'True', module='takeover.py')
text_gate('N19a-outside-session-name', SCRIPT, '[[ "$session" =~ ^[A-Za-z0-9_.-]+$ && ', '[[ ',
          RETIRE + 'test_t22_outside_arguments_and_ledger_classes_are_refused')
text_gate('N19b-outside-owner-address', SCRIPT, ' \\\n        && "${owner:${#prefix}}" =~ ^t[0-9a-z]+$ ]]', ' ]]',
          RETIRE + 'test_t22_outside_arguments_and_ledger_classes_are_refused')
text_gate('N20-hook-stop-hook-active', RUBY_HOOK, '  return if payload["stop_hook_active"]\n', '', HOOK)
text_gate('N21-helper-worker-session', RUBY_HELPER, '    return false if env["COS_WORKER_TASK_ID"].to_s != ""\n', '',
          HOOK)
# Review B1: retirable runs placement-prune's read-only preconditions (shared code, not a copy).
gate('N22a-prune-check-called', 'retirable', 'prune_check(candidates, owner, session, seen)',
     PRUNE + 'test_t44_recurring_block_case_is_gate_blocked_prune', 'None')
gate('N22b-prune-check-called-hook', 'retirable', 'prune_check(candidates, owner, session, seen)', HOOK, 'None')
gate('N23-prune-tab', 'prune_check', 'backend.prune_tab(document, member)',
     PRUNE + 'test_t44_each_prune_refusal_makes_the_row_gate_blocked_prune', 'None')
gate('N24-prune-terminal-identity', 'prune_check', 'backend.prune_check(member, finished=False)',
     PRUNE + 'test_t44_each_prune_refusal_makes_the_row_gate_blocked_prune', 'None')
gate('N25-snapshot-read-only', 'snapshot_hc.SnapshotHc.call', 'tuple(args[:2]) not in self.READS',
     PRUNE + 'test_t44_the_prune_check_backend_refuses_every_write')
gate('N26a-shared-anchor', 'prune_preconditions', "backend.anchor_ok(group['anchor'],anchor)",
     PRUNE + 'test_t44_each_prune_refusal_makes_the_row_gate_blocked_prune', 'None', module='placement.py')
gate('N26b-shared-controller-space', 'prune_preconditions',
     "member['workspace_id'] in (controller_spaces(root,backend,inventory) if spaces is None else spaces)",
     PRUNE + 'test_t44_each_prune_refusal_makes_the_row_gate_blocked_prune', module='placement.py')
gate('N26c-shared-generation', 'prune_preconditions',
     "history_group(registry,member['group_key'],member['generation'])",
     PRUNE + 'test_t44_each_prune_refusal_makes_the_row_gate_blocked_prune',
     "registry['groups'][member['group_key']]", module='placement.py')
text_gate('N27a-quick-scan-reads-nothing', 'placement.py', "records = _task_records(root) if quick else",
          "records = iter(()) if quick else", PRUNE + 'test_t44_each_prune_refusal_makes_the_row_gate_blocked_prune')
gate('N27b-quick-scan-refusals', '_task_records', 'first or not plain or not regular or len(data) != info.st_size',
     PRUNE + 'test_t44_quick_controller_scan_matches_the_full_scan', 'first', module='placement.py')
# Review N1, N2, N4.
text_gate('N28-inspect-not-cancel', 'tasks_impl.py', '    return "inspect"\n', '    return "cancel"\n',
          RETIRABLE + 'test_t12_queued_running_or_retry_worker_is_inspect_never_a_cancellation')
text_gate('N29a-prefilter-removed', RUBY_HELPER, '    return nil unless own_workers?(env, deadline)\n', '', HOOK)
text_gate('N29b-prefilter-unlisted-skips', RUBY_HELPER,
          '    return true unless data["hidden_finished"] == 0',
          '    return false unless data["hidden_finished"] == 0', HOOK)
text_gate('N29c-prefilter-any-parent', RUBY_HELPER, 't["parent"] == me && ', '', HOOK)
text_gate('N30-address-substituted-proof', 'tasks_impl.py', 'proof = placement.resolve_helper_caller("resolve")',
          'proof = placement.caller_proof(owner)', CLI + 'test_t17_address_mode_refuses_a_substituted_proof_provider')


def main():
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument('--output', required=True, type=Path)
    cli.add_argument('--gate', action='append', help='Run only gates whose id starts with this prefix.')
    cli.add_argument('--jobs', type=int, default=2)
    args = cli.parse_args()
    if args.jobs < 1:
        raise ValueError('--jobs must be positive')
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    repo = Path(__file__).resolve().parents[6]
    rows = [row for row in GATES if not args.gate or any(row['id'].startswith(g) for g in args.gate)]
    if not rows:
        raise ValueError('no selected gates')
    template = args.output / '_template'
    shutil.copytree(repo / 'cookbooks/claude-code', template / 'cookbooks/claude-code',
                    ignore=shutil.ignore_patterns('__pycache__'))

    def run(name, tests, row=None, timeout=900):
        directory = args.output / name
        copied = directory / 'repo'
        shutil.copytree(template, copied, copy_function=_link_or_copy)
        scripts = copied / 'cookbooks/claude-code/files/skills/chief-of-staff/scripts'
        if row:
            target = copied / row['module'] if '/' in row['module'] else scripts / row['module']
            source = target.read_text()
            changed = mutate(source, row)
            target.unlink()  # a hard link to the template: replace it, never write through it
            target.write_text(changed)
            if row['module'].endswith(('.sh', '.rb')):
                target.chmod(0o755)
            (directory / 'mutation.diff').write_text(''.join(difflib.unified_diff(
                source.splitlines(True), changed.splitlines(True), fromfile=row['module'], tofile=row['id'])))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', COS_STATE_DIR=str(directory / 'unused-state'))
        env.pop('HC_SOCKET', None)
        result = subprocess.run([sys.executable, '-m', 'unittest', '-v', *tests], cwd=scripts, env=env,
                                capture_output=True, text=True, timeout=timeout)
        output = result.stdout + result.stderr
        (directory / 'output.txt').write_text(output)
        return result.returncode, output

    code, _ = run('baseline', sorted({row['test'] for row in rows}), timeout=3600)
    if code:
        raise RuntimeError('baseline failed; see %s' % (args.output / 'baseline' / 'output.txt'))

    def run_row(row):
        try:
            code, output = run(row['id'], [row['test']], row)
            method = row['test'].rsplit('.', 1)[1]
            killed = (code != 0 and 'FAILED (failures=' in output and '\nERROR:' not in output
                      and not any(text in output for text in ('ImportError:', 'SyntaxError:', 'ModuleNotFoundError:',
                                                              'FileNotFoundError:', 'TimeoutExpired:'))
                      and re.search(r'^FAIL: ' + re.escape(method) + r'\b', output, re.M) is not None)
            return dict(gate=row['id'], module=row['module'], test=row['test'], exit_code=code, killed=killed,
                        log=str(args.output / row['id'] / 'output.txt'))
        except (ValueError, subprocess.TimeoutExpired) as error:
            return dict(gate=row['id'], killed=False, invalid=str(error))

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(run_row, rows))
    (args.output / 'summary.json').write_text(json.dumps(results, indent=2) + '\n')
    for result in results:
        print(result['gate'], 'KILLED' if result['killed'] else 'SURVIVED/INVALID', flush=True)
    return 0 if all(result['killed'] for result in results) else 1


if __name__ == '__main__':
    sys.exit(main())
