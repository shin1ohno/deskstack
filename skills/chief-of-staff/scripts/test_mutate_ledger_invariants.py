#!/usr/bin/env python3
"""Negative controls for the ledger invariants (ledger design sections 4.6 and 6.2).

Each mutation removes one condition (a store condition, a planner check or a model predicate) from a
copy of the scripts and runs the tests that guard it. A mutation counts as killed only when one of those tests
FAILS on an assertion, or ends with the error its row names, and none ends with another error. The unmutated
baseline must pass. Run with --output <dir> to keep one log per mutation. With COS_LEDGER_DYNAMODB_ENDPOINT set,
conformance tests also run on the DynamoDB Local fixture. Without it, a mutation that only that fixture tests is
listed under "skipped" in summary.json.

Usage: test_mutate_ledger_invariants.py --output <dir> [--only <name>] [--require-dynamodb]
"""

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
OPEN = "All(())"   # a condition that always holds, in the closed condition language
CAS = [("ledger_core.py", 'conds = [Eq("seq", head["seq"]), Eq("owner", cmd.actor)]', 'conds = [Eq("owner", cmd.actor)]'),
       ("ledger_core.py", '"doc": model.event_doc(event)}, Absent()))', f'"doc": model.event_doc(event)}}, {OPEN}))')]
CONF = "test_ledger_conformance.{fixture}.test_"
ITEMS = "test_ledger_items."
# A row is (name, edits, tests) or (name, edits, tests, error). error is the exception that the named tests end with
# instead of a failed assertion (or a tuple of them), where the mutant lets another exception through than the test
# expects.
CANCELLED = "ledger_model.Unavailable: busy: conflicting writers kept cancelling the transaction"
SERVICE = "ledger_model.Rejected: ValidationException: "   # DynamoDB refuses what the guard would have stopped
NOT_RAISED = "AttributeError: '_AssertRaisesContext' object has no attribute 'exception'"

MUTATIONS = [
    ("per-task CAS: HEAD seq and EV# create-only", CAS, [CONF + "two_racing_submitters_exactly_one_wins_and_loser_rereads"]),
    ("state machine: builder check and transition predicate", [
        ("ledger_core.py", 'if state not in model.TRANSITIONS.get(task["state"], set()):', "if False:"),
        ("ledger_model.py", '    old, new = before.get("state"), after.get("state")\n    if event_type in',
         '    return None\n    old, new = before.get("state"), after.get("state")\n    if event_type in')],
     [CONF + "every_transition_pair_is_allowed_or_rejected_with_todays_text"], CANCELLED),
    ("attempt reserved only from queued, retry, needs-user", [
        ("ledger_core.py", 'if task["state"] not in model.RESERVE_FROM:', "if False:"),
        ("ledger_model.py", '    old, new = before.get("state"), after.get("state")\n    if event_type in',
         '    return None\n    old, new = before.get("state"), after.get("state")\n    if event_type in')],
     [CONF + "attempt_reservation_only_from_reserve_states"]),
    ("transition predicate alone (model)", [
        ("ledger_model.py", '    old, new = before.get("state"), after.get("state")\n    if event_type in',
         '    return None\n    old, new = before.get("state"), after.get("state")\n    if event_type in')],
     ["test_ledger_model.InvariantTests.test_transition_predicate"]),
    ("event field registry", [
        ("ledger_core.py", 'if field not in allowed | model.ALWAYS_FIELDS:', "if False:"),
        ("ledger_core.py", '        if field == "history":\n            raise', '        if False:\n            raise')],
     [CONF + "event_types_cannot_change_fields_outside_their_registry"]),
    ("lease condition at commit", [("ledger_core.py", 'return Check(key, Eq("epoch", epoch))', f"return Check(key, {OPEN})")],
     [CONF + "lease_superseded_between_plan_and_commit_is_rejected"]),
    ("lease check in the planner", [
        ("ledger_core.py", 'if lease is None or epoch is None or lease.get("epoch") != epoch:', "if False:")],
     [CONF + "superseded_lease_is_rejected"], CANCELLED),
    ("handoff target lease at commit", [
        ("ledger_core.py", 'return Check(key, Eq("epoch", lease["epoch"]))', f"return Check(key, {OPEN})")],
     [CONF + "handoff_target_lease_released_between_plan_and_commit_is_rejected"]),
    ("owner check", [("ledger_core.py", 'if head["owner"] != cmd.actor:', "if False:")],
     [CONF + "only_the_owner_mutates"], CANCELLED),
    ("Linear child sentinel create-only", [
        ("ledger_core.py", '"sentinel" if key[0] in {"U#LINEAR", "PR#OPEN"} or key[0].startswith("O#") else "owned",\n                Put(item, Absent()))',
         f'"sentinel" if key[0] in {{"U#LINEAR", "PR#OPEN"}} or key[0].startswith("O#") else "owned",\n                Put(item, Absent() if key[0] != "U#LINEAR" else {OPEN}))')],
     [CONF + "linear_child_race_exactly_one_wins"]),
    ("Linear role checks", [("ledger_core.py", 'add("sentinel", Check(key, Absent()))', f'add("sentinel", Check(key, {OPEN}))')],
     [CONF + "linear_roles_race_exactly_one_wins"]),
    ("lineage head version and chain entry create-only", [
        ("ledger_core.py", 'add("sentinel", Update(key, attrs, (), Eq("ver", head["ver"])))', f'add("sentinel", Update(key, attrs, (), {OPEN}))'),
        ("ledger_core.py", '"line": line, "sha256": digest}, Absent()))', f'"line": line, "sha256": digest}}, {OPEN}))')],
     [CONF + "lineage_budget_three_members_race_for_the_last_attempt"]),
    ("lineage budget comparison", [("ledger_core.py", 'if spent >= task["max_attempts"]:', "if False:")],
     [CONF + "lineage_budget_three_members_race_for_the_last_attempt"]),
    ("fresh-worker pane sentinel create-only", [
        ("ledger_core.py", '"attempt": attempt["number"]},\n                                Absent()))',
         f'"attempt": attempt["number"]}},\n                                {OPEN}))')],
     [CONF + "fresh_worker_pane_race_exactly_one_wins"]),
    ("fresh-worker pane check in the planner", [
        ("ledger_core.py", 'if after.get("fresh_worker") and (existing is not None', 'if False and (existing is not None')],
     [CONF + "fresh_worker_pane_is_never_reused"]),
    ("pane sentinels follow a handoff", [
        ("ledger_core.py", '    if before.get("owner") != after.get("owner"):\n        for pane', '    if False:\n        for pane')],
     [CONF + "fresh_worker_pane_is_never_reused_after_handoff"]),
    ("PR outcome recorded once (with the HEAD CAS removed)", CAS + [
        ("ledger_core.py", 'add("sentinel", Update(key, attrs, (), Absent("outcome")))', f'add("sentinel", Update(key, attrs, (), {OPEN}))'),
        ("ledger_core.py", 'add("sentinel", Delete(key, Present()))', f'add("sentinel", Delete(key, {OPEN}))')],
     [CONF + "pr_merge_is_recorded_exactly_once"]),
    ("envelope create-only", [
        ("ledger_core.py", '"sk": "ENV", "body": fact.body, "sha256": digest}, Absent()))', f'"sk": "ENV", "body": fact.body, "sha256": digest}}, {OPEN}))')],
     [CONF + "envelope_is_create_only_and_only_the_live_attempt_publishes"]),
    ("only the live attempt writes facts", [
        ("ledger_core.py", '    if type(nonce) is not str or not nonce:\n',
         f'    return [Check(model.attempt_key(task_id, attempt), {OPEN}), Check(model.head_key(task_id), {OPEN})]\n    if type(nonce) is not str or not nonce:\n')],
     [CONF + "envelope_is_create_only_and_only_the_live_attempt_publishes"],
     "ledger_model.Conflict: fact key reused with a different body"),
    # The planner's missing-nonce guard has no mutation of its own: without it the commit condition
    # Eq(nonce) still rejects the fact (Eq never matches an absent or different nonce), so removing the
    # guard is an equivalent mutant. The commit condition is the enforcing check and is mutated here.
    ("attempt nonce condition at commit", [
        ("ledger_core.py", 'All((Eq("nonce", nonce), Absent("ended_at")))', 'All((Absent("ended_at"),))')],
     [CONF + "a_fact_or_envelope_without_the_attempt_nonce_is_rejected"]),
    ("inbox ack owner condition at commit", [
        ("ledger_core.py", '               Check(model.head_key(task_id), Eq("owner", controller))]', f'               Check(model.head_key(task_id), {OPEN})]')],
     [CONF + "a_former_owner_cannot_ack_after_a_handoff_commits_before_its_ack"]),
    ("receive binds the published sha", [("ledger_core.py", 'if p.get("sha256") != item["sha256"]:', "if False:")],
     [CONF + "receive_binds_the_published_sha"]),
    ("accepted needs the latest passing check", [
        ("ledger_model.py", '    checks = attempt.get("checks") or []\n    if not checks:', '    return None\n    checks = attempt.get("checks") or []\n    if not checks:')],
     [CONF + "accepted_needs_the_latest_passing_check_after_the_receipt"]),
    ("inbox fact key create-only", [
        ("ledger_core.py", '"sk": "MSG#" + fact.key, "body": fact.body, "sha256": digest}, Absent()))', f'"sk": "MSG#" + fact.key, "body": fact.body, "sha256": digest}}, {OPEN}))')],
     [CONF + "fact_key_is_create_only"]),
    ("worker state last-writer-wins by seq", [("ledger_core.py", 'Lt("ver", fact.seq)', OPEN)],
     [CONF + "worker_state_is_last_writer_wins_by_seq"]),
    ("request_id replay", [
        ("ledger_core.py", "    if request is not None:\n        if request", "    if False:\n        if request"),
        ("ledger_core.py", '"digest": cmd.digest(), "ttl": ctx.now + REQUEST_TTL}, Absent()))', f'"digest": cmd.digest(), "ttl": ctx.now + REQUEST_TTL}}, {OPEN}))')],
     [CONF + "replayed_request_id_returns_stored_response_and_one_event",
      CONF + "crash_between_transact_and_response_is_resolved_by_the_request_item"],
     ("ledger_model.Conflict: conflict", "ledger_model.Rejected: invalid transition")),
    ("100-operation limit", [("item_store.py", "if len(ops) > MAX_OPERATIONS:", "if False:")],
     [CONF + "a_101_operation_writeset_is_refused_before_the_store"], SERVICE + "Member must have length"),
    ("400 KB item limit", [("item_store.py", "if size > MAX_ITEM_BYTES:", "if False:")],
     [CONF + "an_item_over_400_kb_is_refused"], SERVICE + "Item size has exceeded"),
    ("expired items are invisible (SQLite)", [
        ("item_store.py", '(pk, sk, self._now())).fetchone()', '(pk, sk, 0)).fetchone()'),
        ("item_store.py", 'args = [pk, self._now()]', 'args = [pk, 0]')],
     ["test_ledger_conformance.SqliteConformance.test_an_item_whose_ttl_passed_is_invisible_and_absent"]),
    ("expired items are invisible (DynamoDB filter)", [
        ("item_store.py", "        if ttl is not None and ttl <= self._now():\n            return None\n", ""),
        ("item_store.py", 'return (f"(attribute_not_exists({self.name(\'pk\')}) OR "\n                        f"(attribute_exists({ttl}) AND {ttl} <= {self.value(self.now)}))")',
         'return f"attribute_not_exists({self.name(\'pk\')}) AND attribute_not_exists({ttl})"')],
     ["test_ledger_conformance.DynamoLocalConformance.test_an_item_whose_ttl_passed_is_invisible_and_absent"]),
    ("SQLite BEGIN IMMEDIATE", [("item_store.py", 'self.connection.execute("BEGIN IMMEDIATE")', 'self.connection.execute("BEGIN")')],
     ["test_item_store.SqliteWriterTests.test_two_writers_checking_the_same_condition_cannot_both_commit"],
     "ledger_model.Unavailable: busy: database is locked"),
    ("all-or-nothing transact (SQLite)", [("item_store.py", "            if any(reasons):\n                raise Cancelled(reasons)\n", "")],
     ["test_ledger_conformance.SqliteConformance.test_conditions_are_all_or_nothing"]),
    ("secret refusal", [("ledger_model.py", '    if isinstance(value, str):\n        if any(pattern', '    return\n    if isinstance(value, str):\n        if any(pattern')],
     [CONF + "secret_shaped_values_are_refused_without_echo"]),
    ("feed overlap window", [("ledger_core.py", 'start = cursor["ms"] - FEED_WINDOW_MS', 'start = cursor["ms"]')],
     [CONF + "feed_delivers_every_change_at_least_once_including_late_keys"]),
    ("bounded retries of transient faults", [("ledger_core.py", "RETRIES = 3", "RETRIES = 0")],
     [CONF + "transient_faults_are_retried_at_most_three_times"], "ledger_model.Unavailable: busy"),
    ("worker plans write only W#/FEED# items", [
        ("ledger_core.py", '    for op in ops:\n        if not isinstance(op, Check) and not (op.key[0].startswith("W#")',
         '    ops.append(Put({"pk": "T#" + fact.task_id, "sk": "HEAD", "state": "x"}))\n    for op in ops[:-1]:\n        if not isinstance(op, Check) and not (op.key[0].startswith("W#")')],
     [CONF + "worker_plans_write_only_worker_items"]),
    ("DynamoDB expression without redundant parentheses", [
        ("item_store.py", "            if len(parts) <= 1:\n                return parts[0] if parts else None   # DynamoDB rejects redundant parentheses\n",
         "            if not parts:\n                return None\n"),
        ("item_store.py", '            if not cond.values:\n                pk = self.name("pk")\n', '            if False:\n                pk = self.name("pk")\n')],
     ["test_ledger_conformance.DynamoLocalConformance.test_condition_edge_cases_behave_the_same"],
     SERVICE + "Invalid ConditionExpression"),
    ("mirror: HEAD seq and owner CAS, REQ# and EV# create-only", [
        ("ledger_core.py", 'All((Eq("seq", seq), Eq("owner", head["owner"])))', OPEN),
        ("ledger_core.py", 'add("request", Put(request_item, Absent()))', f'add("request", Put(request_item, {OPEN}))')],
     ["test_ledger_mirror.MirrorKernelTests.test_every_write_is_one_transaction_under_head_seq_and_request_absent"]),
    # The two session checks are separate mutations (review 2fa457780a0140b9 N5): each must be caught alone.
    ("mirror: HEAD owner in the caller session", [
        ("ledger_core.py", 'if model.controller_session(head["owner"]) != session:', "if False:")],
     ["test_ledger_mirror.MirrorReviewRegressionTests.test_n5_another_session_cannot_take_a_task_by_naming_itself_the_new_owner"]),
    ("mirror: owner after the change in the caller session", [
        ("ledger_core.py", 'if model.controller_session(after.get("owner") or "") != session:', "if False:")],
     ["test_ledger_mirror.MirrorKernelTests.test_another_sessions_task_and_its_head_stay_untouched",
      "test_ledger_mirror.MirrorThroughHandlerTests.test_a_session_cannot_mirror_into_another_sessions_task"],
     "KeyError: 'error'"),
    ("mirror: the task keeps its id", [("ledger_core.py", 'if after.get("id") != cmd.task_id:', "if False:")],
     ["test_ledger_mirror.MirrorReviewRegressionTests.test_n3_an_event_cannot_move_the_task_to_another_id"]),
    ("mirror: an older snapshot never rolls the service back", [
        ("ledger_core.py", "if digest is not None and digest != now_sha and digest in held:", "if False:")],
     ["test_ledger_mirror.MirrorReviewRegressionTests.test_n4_an_older_snapshot_never_rolls_the_service_back",
      "test_ledger_mirror.MirrorReviewRegressionTests.test_n4_a_write_that_never_reached_the_service_is_refused_once_a_later_one_did"]),
    ("mirror: the result must be the files' task", [
        ("ledger_core.py", "if model.task_digest(after) != after_sha:", "if False:")],
     ["test_ledger_mirror.MirrorKernelTests.test_a_change_that_does_not_reproduce_the_files_is_refused"]),
    ("lease claim: a resend of the current claim is a replay", [
        ("ledger_core.py", "if claim is not None and claim == held:", "if False:")],
     [CONF + "a_lost_lease_answer_is_replayed",
      "test_lambda_handler.SqliteHandler.test_a_lost_lease_answer_is_replayed"],
     "ledger_model.Conflict: lease_superseded"),
    # The planner's check and the condition at commit are one rule: with either left, the other still refuses.
    ("save: the actor's lease epoch", [
        ("ledger_core.py", "    lease = _lease_check(snap, cmd.actor, cmd.lease_epoch)\n    current = ",
         f"    lease = Check(model.lease_key(cmd.actor), {OPEN})\n    current = ")],
     [CONF + "save_on_a_superseded_lease_is_refused",
      CONF + "a_save_whose_lease_is_superseded_between_plan_and_commit_is_refused"], NOT_RAISED),
    ("save: the expected seq", [("ledger_core.py", "    if cmd.expected_seq != seq:", "    if False:")],
     [CONF + "a_save_on_an_old_seq_is_refused_even_when_the_task_looks_the_same",
      CONF + "two_savers_exactly_one_wins"]),
    # A save may break none of the rules the commands keep (review of #1528, N1, N2 and N4).
    ("save: attempts are kept, numbered and reserved one at a time", [
        ("ledger_model.py", '    if problem:\n        return problem\n    if reserving and', "    if reserving and")],
     [CONF + "a_save_neither_drops_renumbers_duplicates_nor_over_adds_attempts"]),
    ("save: a reservation may add any number of attempts", [
        ("ledger_model.py", "    if len(added) > 1:", '    if len(added) > 1 and event_type != "attempt":')],
     [CONF + "a_save_neither_drops_renumbers_duplicates_nor_over_adds_attempts"]),
    ("save: the attempt budget", [("ledger_model.py", 'if reserving and len(kept) > before["max_attempts"]:', "if False:")],
     [CONF + "a_save_neither_drops_renumbers_duplicates_nor_over_adds_attempts"]),
    ("save: the acceptance rule", [("ledger_model.py", '    if new == "accepted" and old != new:', "    if False:")],
     [CONF + "a_save_accepts_an_envelope_v1_task_only_as_the_accepted_command_does"]),
    ("acceptance: a received envelope, also with a waiver", [("ledger_model.py", "    if not envelope:\n", "    if False:\n")],
     [CONF + "a_save_accepts_a_failed_envelope_only_with_the_owner_waiver_it_records"]),
    ("save: only the accepting entry waives", [
        ("ledger_model.py", 'for entry in after["history"][len(before["history"]):]:\n        if entry.get("state") == "accepted":',
         'for entry in after["history"]:\n        if True:')],
     [CONF + "a_save_accepts_a_failed_envelope_only_with_the_owner_waiver_it_records"]),
    ("save: a check may be missing only on a read-only review", [
        ("ledger_model.py", "unchecked=not checks and is_read_only_review_task(before))", "unchecked=not checks)")],
     [CONF + "a_save_accepts_a_read_only_review_without_a_check"]),
    ("save: deferred criteria need the covering check", [
        ("ledger_model.py", '            and set(deferred["criteria"]) <= set(latest.get("covers") or [])):', "            ):")],
     [CONF + "a_save_accepts_owner_deferred_criteria_only_as_the_controller_verified_them"]),
    ("save: the new owner's lease in the planner", [
        ("ledger_core.py", '    if after["owner"] != cmd.actor:\n', "    if False:\n")],
     [CONF + "a_save_hands_a_task_only_to_a_controller_that_holds_a_lease"]),
    ("save: the new owner's lease at commit", [
        ("ledger_core.py", "    for check in leases:\n", "    for check in leases[:1]:\n")],
     [CONF + "a_save_whose_new_owner_loses_the_lease_between_plan_and_commit_is_planned_again"]),
    ("task_list: a page after the last possible id", [
        ("ledger_core.py", 'if after is not None and after > "\\U0010ffff":', "if False:")],
     ["test_ledger_conformance.DynamoLocalConformance.test_task_list_after_the_last_possible_id_is_an_empty_page",
      "test_lambda_handler.DynamoHandler.test_task_list_pages"],
     SERVICE + "Invalid KeyConditionExpression"),
    # Compare-and-swap mutations that survived the first suite (review of #1528, N5).
    ("save: an expected seq ahead of the task", [
        ("ledger_core.py", "    if cmd.expected_seq != seq:", "    if cmd.expected_seq < seq:")],
     [CONF + "a_save_on_a_seq_the_task_has_not_reached_is_refused"], NOT_RAISED),
    ("lease claim: only the last replaced claim is remembered", [
        ("ledger_core.py", "[*replaced, held][-CLAIMS_KEPT:]", "[held]")],
     [CONF + "a_claim_replaced_many_takeovers_ago_is_still_refused"], NOT_RAISED),
    ("record: the seq is read from HEAD after the events", [
        ("ledger_core.py", '"seq": events[-1]["seq"], "sha256"', '"seq": self.head(task_id)["seq"], "sha256"')],
     [CONF + "a_record_read_while_the_task_changes_names_the_seq_of_the_task_it_carries"]),
    ("Query goes on past a page that filtered rows left short", [
        ("item_store.py", 'if "LastEvaluatedKey" not in response:', "if True:")],
     ["test_item_store.DynamoQueryTests.test_query_sends_limit_and_pages_past_filtered_rows",
      "test_ledger_conformance.DynamoLocalConformance.test_a_limited_query_counts_only_the_rows_it_returns"]),
    ("SigV4 canonical request", [("sigv4.py", 'canonical_headers = "".join(f"{name.lower()}:', 'canonical_headers = "".join(f"{name}:')],
     ["test_item_store.SigV4Tests.test_aws_published_example"]),
    # Item records (unified ledger, plan sections 4.2 and 4.6): the lifecycle, the gates, the append-only log and the
    # client's item mirror. Each guard is removed alone; the mirror's overlay check is weakened two ways, so the work
    # host and the host without an overlay each have a mutant of their own.
    ("items: a closed item takes only item-seen", [
        ("ledger_model.py", '    if result["closed"]:\n        raise ClosedItem(', '    if False:\n        raise ClosedItem(')],
     [ITEMS + "LifecycleTests.test_refused_writes_leave_the_log_unchanged"]),
    ("items: item-seen only after item-close", [
        ("ledger_model.py", '        if not result["closed"]:\n            raise ItemRejected(', '        if False:\n            raise ItemRejected(')],
     [ITEMS + "LifecycleTests.test_seen_is_only_for_a_closed_item"]),
    ("items: GT20 decision options and decider", [
        ("ledger_model.py", "    problems = decision_option_problems(after.get(\"options\") or [])\n    if problems:",
         "    problems = decision_option_problems(after.get(\"options\") or [])\n    if False:"),
        ("ledger_model.py", '    if not after.get("decider"):\n        return [("GT20"', '    if False:\n        return [("GT20"')],
     [ITEMS + "GateTests.test_gt20_a_decision_needs_valid_options_and_a_decider"]),
    ("items: GT26 the decider is the owner", [("ledger_model.py", "    if after[\"decider\"] != SELF_PERSON:", "    if False:")],
     [ITEMS + "GateTests.test_gt26_a_decision_is_never_put_to_the_owner_for_someone_else"]),
    ("items: the planner applies the gates", [
        ("ledger_core.py", "for gate, message in model.item_violations(event, before, after):", "for gate, message in []:")],
     [ITEMS + "GateTests.test_gt20_a_decision_needs_valid_options_and_a_decider",
      ITEMS + "GateTests.test_gt26_a_decision_is_never_put_to_the_owner_for_someone_else"]),
    ("items: the files log keeps each item's seq", [
        ("ledger_store.py", '        if len(held) != expected_seq or event["seq"] != expected_seq + 1:', "        if False:")],
     [ITEMS + "StaleWriterTests.test_a_stale_writer_cannot_append_past_the_item"]),
    ("items: EV# create-only and HEAD seq on an ItemStore", [
        ("ledger_core.py", '"doc": model.event_doc(event)}, Absent()),\n           Put({"pk": log[0]',
         f'"doc": model.event_doc(event)}}, {OPEN}),\n           Put({{"pk": log[0]'),
        ("ledger_core.py", 'Absent() if expected_seq == 0 else Eq("seq", expected_seq))', f"Absent() if expected_seq == 0 else {OPEN})"),
        ("ledger_core.py", 'Put({"pk": log[0], "sk": log[1], "item": item_id, "seq": seq}, Absent())',
         f'Put({{"pk": log[0], "sk": log[1], "item": item_id, "seq": seq}}, {OPEN})')],
     [ITEMS + "StaleWriterTests.test_a_stale_writer_cannot_append_past_the_item"]),
    ("items: a torn last line is refused", [
        ("ledger_store.py", '        if data and not data.endswith(b"\\n"):', "        if False:")],
     [ITEMS + "FilesLogTests.test_a_torn_last_line_is_refused_not_read_past"]),
    ("items: the remote import sends no item", [
        ("ledger_import.py", "        if self.store is None:\n            return\n        path = root / ITEMS_DIR",
         "        path = root / ITEMS_DIR")],
     [ITEMS + "RoundTripTests.test_the_remote_import_never_sends_an_item"]),
    ("item mirror: nothing without the items key", [
        ("ledger_client.py", '    if config.get("items") not in ledger_store.ITEM_MIRROR_MODES:\n        return',
         "    if False:\n        return")],
     [ITEMS + "ItemMirrorTests.test_no_items_key_sends_nothing"]),
    ("item mirror: a body field added to the metadata", [
        ("ledger_model.py", 'ITEM_MIRROR_FIELDS = ("record", "item_id",', 'ITEM_MIRROR_FIELDS = ("title", "record", "item_id",'),
        ("ledger_model.py", '        "record": ITEM_RECORD, "item_id": event["item_id"],',
         '        "title": projection.get("title"), "record": ITEM_RECORD, "item_id": event["item_id"],')],
     [ITEMS + "ItemMirrorTests.test_metadata_sends_exactly_the_metadata_keys_and_no_item_text"]),
    ("item mirror: a work config carries no items", [
        ("ledger_store.py", '        if boundary != "personal":\n            raise ConfigError("ledger config %s: \\"items\\" is for',
         '        if False:\n            raise ConfigError("ledger config %s: \\"items\\" is for'),
        ("ledger_store.py", '        if backend != "dual":\n            raise ConfigError("ledger config %s: \\"items\\" needs',
         '        if False:\n            raise ConfigError("ledger config %s: \\"items\\" needs')],
     [ITEMS + "ItemMirrorTests.test_a_work_config_refuses_items"]),
    ("item mirror: sends only under a personal dual config", [
        ("ledger_client.py", '    if config.get("backend") != "dual" or config.get("boundary") != "personal":', "    if False:")],
     [ITEMS + "ItemMirrorTests.test_a_work_config_refuses_items"]),
    ("item mirror: a host the overlay lists", [
        ("ledger_client.py", "    if site.boundary_of_this_host(host if host is not None else hostname()) != site.PERSONAL:\n        return \"a work host never mirrors",
         "    if site.overlay_problem() is not None:\n        return \"a work host never mirrors")],
     [ITEMS + "ItemMirrorTests.test_a_host_the_overlay_lists_never_mirrors_even_when_configured"]),
    ("item mirror: a host without the overlay", [
        ("ledger_client.py", "    if site.boundary_of_this_host(host if host is not None else hostname()) != site.PERSONAL:\n        return \"a work host never mirrors",
         "    if site.listed_work_host(host if host is not None else hostname()):\n        return \"a work host never mirrors")],
     [ITEMS + "ItemMirrorTests.test_a_host_without_the_overlay_never_mirrors_even_when_configured"]),
]


def expand(test_ids, dynamodb):
    result = []
    for test in test_ids:
        if "{fixture}" in test:
            result.append(test.format(fixture="SqliteConformance"))
            if dynamodb:
                result.append(test.format(fixture="DynamoLocalConformance"))
        elif ".Dynamo" in test and not dynamodb:   # every class of that fixture
            continue
        else:
            result.append(test)
    return result


def run_tests(directory, test_ids, log):
    env = {**os.environ, "PYTHONPATH": str(directory), "PYTHONDONTWRITEBYTECODE": "1"}
    process = subprocess.run([sys.executable, "-m", "unittest", *test_ids], cwd=directory, env=env,
                             capture_output=True, text=True, timeout=900)
    log.write_text(f"$ python3 -m unittest {' '.join(test_ids)}\nexit {process.returncode}\n"
                   f"--- stdout\n{process.stdout}\n--- stderr\n{process.stderr}\n", encoding="utf-8")
    return process.returncode, process.stdout + process.stderr


def killed(code, output, test_ids, error=None):
    """Whether a named test failed because of the mutation: on an assertion, or with the row's own error.

    Any other error, such as a failed import or a changed environment, shows nothing about the guard, so a run that
    reports one never counts."""
    found = set()
    for report in re.split(r"^={70}\n", output, flags=re.M)[1:]:
        # "FAIL: test_x (module.Class)", and since Python 3.11 "FAIL: test_x (module.Class.test_x)".
        head = re.match(r"(FAIL|ERROR): (\w+) \(([\w.]+)\)", report)
        if head is None:
            return False   # the error of a class or a module, which names no test
        kind, method, case = head.groups()
        last = re.split(r"^-{70}\nRan ", report, flags=re.M)[0].rstrip().splitlines()[-1]
        if kind == "ERROR" and (error is None or not last.startswith(error)):
            return False
        found.add(case if case.endswith("." + method) else f"{case}.{method}")
    return code != 0 and not found.isdisjoint(test_ids)


def mutated_copy(edits, directory):
    directory = Path(directory)
    shutil.copytree(HERE, directory, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    for name, old, new in edits:
        text = (directory / name).read_text(encoding="utf-8")
        if text.count(old) != 1:
            raise SystemExit(f"mutation anchor not found exactly once in {name}: {old[:60]!r}")
        (directory / name).write_text(text.replace(old, new), encoding="utf-8")
    for name in sorted({name for name, _old, _new in edits}):
        try:
            ast.parse((directory / name).read_text(encoding="utf-8"))
        except SyntaxError as error:
            raise SystemExit(f"the mutation does not parse in {name}: {error}")
    return directory


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("--output", required=True)
    cli.add_argument("--only")
    cli.add_argument("--require-dynamodb", action="store_true",
                     help="fail when COS_LEDGER_DYNAMODB_ENDPOINT is not set, instead of skipping mutations (for CI)")
    args = cli.parse_args(argv)
    dynamodb = bool(os.environ.get("COS_LEDGER_DYNAMODB_ENDPOINT"))
    if args.require_dynamodb and not dynamodb:
        print("--require-dynamodb: COS_LEDGER_DYNAMODB_ENDPOINT is not set", file=sys.stderr)
        return 2
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    selected = [m for m in MUTATIONS if not args.only or args.only in m[0]]
    baseline_ids = sorted({test for row in selected for test in expand(row[2], dynamodb)})
    baseline, text = run_tests(HERE, baseline_ids, output / "00-baseline.log")
    summary = {"baseline_exit": baseline, "dynamodb": dynamodb, "mutations": [], "skipped": []}
    if baseline != 0:
        print("baseline failed; no mutation ran\n" + "\n".join(text.splitlines()[-60:]), file=sys.stderr)
        selected = []
    for index, (name, edits, tests, *error) in enumerate(selected, 1):
        ids = expand(tests, dynamodb)
        if not ids:
            summary["skipped"].append({"mutation": name, "reason": "COS_LEDGER_DYNAMODB_ENDPOINT is not set"})
            continue
        with tempfile.TemporaryDirectory(prefix="ledger-mutant-") as scratch:
            directory = mutated_copy(edits, scratch)
            code, text = run_tests(directory, ids, output / f"{index:02d}-{name.split(':')[0].replace(' ', '-').replace('/', '-')}.log")
        summary["mutations"].append({"mutation": name, "tests": ids, "exit": code, "killed": killed(code, text, ids, *error)})
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    survivors = [m["mutation"] for m in summary["mutations"] if not m["killed"]]
    print(json.dumps({"baseline_exit": baseline, "mutations": len(summary["mutations"]),
                      "skipped": len(summary["skipped"]), "survivors": survivors}))
    return 0 if baseline == 0 and not survivors else 1


if __name__ == "__main__":
    sys.exit(main())
