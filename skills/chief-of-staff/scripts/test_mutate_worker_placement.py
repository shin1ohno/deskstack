#!/usr/bin/env python3
"""Exercise one production placement guard per private copy, in parallel."""
import argparse
import ast
import concurrent.futures
import difflib
import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

GATES=[]


def gate(identifier,function,expression,test,replacement='False',module='placement.py'):
    GATES.append(dict(id=identifier,function=function,expression=expression,
                      replacement=replacement,module=module,
                      test='test_worker_placement.PlacementTest.'+test))


def text_gate(identifier,module,old,new,test):
    GATES.append(dict(id=identifier,module=module,old=old,replacement=new,test=test,function='text'))


gate('G01-socket','Herdr.__init__',"proof.get('socket') != socket",'test_endpoint_constructor_and_inventory_each_guard')
gate('G01-pane','Herdr.__init__',"proof.get('pane_id') != pane",'test_endpoint_constructor_and_inventory_each_guard')
gate('G01-session','Herdr.__init__',"proof.get('session') != session",'test_endpoint_constructor_and_inventory_each_guard')
gate('G01-machine','Herdr.__init__',"len(profile) != 1 or profile[0].get('session') != session",'test_endpoint_constructor_and_inventory_each_guard')
gate('G01-core','Hc.check_core',"self.call('server', 'status', '--json')['core']['id'] != self.target['socket_or_core']",'test_endpoint_constructor_and_inventory_each_guard')
gate('G01-controller','Herdr.inventory',"self.controller and self.controller not in panes",'test_endpoint_constructor_and_inventory_each_guard')
gate('G01-hc-controller','Hc.check_core',"controller.get('address') != self.controller or controller.get('state') != 'live'",'test_endpoint_constructor_and_inventory_each_guard')
gate('G01-HC_SOCKET','Hc.__init__',"'HC_SOCKET' in os.environ",'test_endpoint_constructor_and_inventory_each_guard')
gate('G02-full-key','reconcile_group',"group.get('key') != group_key(group['creator_owner'], group['target']) or group['target'] != backend.target",'test_group_full_key_and_controller_space_exclusion')
gate('G02-reuse','open_allocation',"registry['groups'].get(key)",'test_group_and_allocation_reuse','None')
gate('G03-idempotence','open_allocation',"member and member.get('generation') is not None",'test_group_and_allocation_reuse')
gate('G03-native-workspace','created_identity',"member['role']!='anchor' and identity['workspace_id']!=member['workspace_id']",'test_native_response_workspace_cannot_redirect_creation_or_recovery')
gate('G04-receipt-hash','check_receipt',"hashlib.sha256(raw).hexdigest() != expected",'test_receipt_path_hash_and_decoded_identity_each_condition')
gate('G04-path','validate_record',"path != expected",'test_receipt_path_hash_and_decoded_identity_each_condition')
gate('G04-hc-owned-labels','validate_record',"allocator_labels(native_labels) != owned",'test_hc_readback_owned_label_change_or_loss_fails')
gate('G04-hc-notify','validate_record',"facts.get('notify') is not False",'test_hc_readback_owned_label_change_or_loss_fails')
gate('G04-label','new_group',"existing_id not in historical_ids and (existing.get('label') == group['name'] or existing.get('name') == group['name'] or (group['workspace_id'] and existing.get('id') == group['workspace_id']))",'test_foreign_label_and_missing_receipt_cannot_be_adopted')
gate('G05-group-intent','recover_creation',"raise ValueError('ambiguous native creation without a saved response; never create again')",'test_native_creation_response_loss_never_duplicates',"raise (backend.call('workspace','create','--cwd',member['cwd'],'--label',member['label'],'--no-focus'), ValueError('ambiguous'))[1]")
gate('G05-member-intent','recover_creation',"raise ValueError('ambiguous native creation without a saved response; never create again')",'test_native_member_response_loss_never_duplicates',"raise (backend.call('tab','create','--workspace',member['workspace_id'],'--cwd',member['cwd'],'--label',member['label'],'--no-focus'), ValueError('ambiguous'))[1]")
for field in ['terminal_id','pane_id','tab_id','workspace_id']:
    actual='native_pane' if field=='pane_id' else field
    gate('G06-'+field,'Herdr.anchor_ok',f"item.get('{field}') != anchor.get('{actual}')",'test_anchor_each_native_identity_and_foreground_gate')
gate('G06-agent','Herdr.anchor_ok',"check_agent and item.get('agent')",'test_anchor_each_native_identity_and_foreground_gate')
for label,expr in [('one','len(foreground) != 1'),('shell','not process.get(\'shell_pid\')'),
                   ('foreground',"foreground[0].get('pid') != process['shell_pid']"),
                   ('program',"Path(foreground[0].get('argv', [''])[0]).name not in {'sh', 'bash', 'zsh', 'fish', 'nu'}")]:
    gate('G06-'+label,'Herdr.anchor_ok',expr,'test_anchor_each_native_identity_and_foreground_gate')
for label,expr in [('agent',"check_agent and (item.get('reported') or item.get('status') is not None)"),
                  ('state',"item.get('state') != 'live'"),('argv',"item.get('argv') != response.get('argv')"),
                  ('pid',"not item.get('pid')"),('foreground',"item.get('foreground', {}).get('pid') != item.get('pid')"),
                  ('space',"item.get('workspace_id') != anchor['workspace_id']"),('tab',"item.get('tab_id') != anchor['tab_id']")]:
    gate('G06-hc-'+label,'Hc.anchor_ok',expr,'test_anchor_each_native_identity_and_foreground_gate')
gate('G07-controller-space','reconcile_group',"group['workspace_id'] in controller_spaces(root, backend, inventory)",'test_group_full_key_and_controller_space_exclusion')
gate('G08-old-missing','open_allocation',"state != 'ready' or item is None",'test_owner_closed_group_preserves_old_bindings')
gate('G09-location','reconcile_group',"item is not None and (relocated(backend, member, item) or item.get('pane_id') != member.get('native_pane', member['pane']))",'test_moved_member_is_drift_and_never_rebound')
NO_LEAF='test_hc_member_without_a_layout_leaf_is_not_a_moved_member'
gate('G09-no-leaf','relocated',"isinstance(backend, Hc) and item.get('workspace_id') is None and item.get('tab_id') is None",NO_LEAF)
gate('G09-no-leaf-hc-only','relocated',"isinstance(backend, Hc)",'test_only_an_hc_terminal_without_any_place_is_not_relocated','True')
gate('G09-other-place','relocated',"item.get('workspace_id') != member['workspace_id'] or item.get('tab_id') != member['tab_id']",NO_LEAF)
gate('G09-terminal','Herdr.locate',"item is not None and item.get('terminal_id') == member.get('terminal_id')",'test_locate_refuses_name_only_replacement',"item is not None")
gate('G10-binding','validate_binding',"item is None or relocated(backend, member, item)",'test_helper_registration_each_allocation_association')
gate('G10-group-ready','validate_binding',"group['state'] != 'ready'",NO_LEAF)
gate('G11-workspace-focus','Herdr.create_group',"'--no-focus'",'test_controller_and_focused_worker_geometry_unchanged',"'--focus'")
gate('G11-tab-focus','Herdr.create_member',"'--no-focus'",'test_controller_and_focused_worker_geometry_unchanged',"'--focus'")
gate('G11-split','Herdr.create_member',"['tab', 'create', '--workspace', group['workspace_id'], '--cwd', cwd, '--label', member['label'], '--no-focus']",'test_controller_and_focused_worker_geometry_unchanged',"['pane', 'split', '--pane', self.controller, '--cwd', cwd]")
gate('G11-focus-restore','Herdr.create_member',"self.call(*args)",'test_controller_and_focused_worker_geometry_unchanged',"(self.call(*args),self.call('pane','focus',self.controller))[0]")
gate('G14-anchor-retirement','Hc.prune_check',"member.get('role') == 'anchor'",'test_finished_anchor_is_never_pruned_as_an_ordinary_member')
gate('G12-live','containers',"item.get('agent') or item.get('reported') or item.get('status') is not None",'test_empty_anchor_positive_and_every_live_agent_negative')
gate('G13-controller','containers',"group['workspace_id'] in controller_spaces(root, backend, inventory)",'test_preview_foreign_controller_foreground_and_incomplete_inventory')
gate('G13-foreign','containers',"len(items) != 1 or len(space['tabs']) != 1 or items[0].get('terminal_id') != group['anchor']['terminal_id']",'test_preview_foreign_controller_foreground_and_incomplete_inventory')
gate('G13-complete','Herdr.inventory',"len(tab_ids)!=len(set(tab_ids)) or {pane.get('tab_id') for pane in items}!=set(tab_ids)",'test_preview_foreign_controller_foreground_and_incomplete_inventory')
gate('G14-bulk-close','containers',"backend.anchor_ok(group['anchor'], anchor, check_agent=False)",'test_empty_anchor_positive_and_every_live_agent_negative',"(backend.anchor_ok(group['anchor'], anchor, check_agent=False), backend.call('workspace', 'close', group['workspace_id']))")
gate('G15-location','settlement_location',"pane.get('tab_id') == member['tab_id']",'test_settlement_location_refuses_moved_allocation','True')
for label,expr in [('address',"item.get('address') != member['pane']"),('created',"item.get('created_ms') != member['created_ms']"),
                  ('labels',"any(item.get('labels', {}).get(key) != value for key, value in member['labels'].items())"),
                  ('notify',"item.get('notify') is not False"),('core',"member.get('core_id') != self.target['socket_or_core']"),
                  ('parent',"item.get('parent') != member.get('parent')"),('expected-parent',"item.get('parent') != member.get('expected_parent')"),
                  ('name',"item.get('name') != member.get('agent_name')"),('cwd',"item.get('cwd') != member.get('cwd')"),
                  ('argv',"member.get('expected_argv') is not None and item.get('argv') != member['expected_argv']"),
                  ('outlive',"item.get('die_with_parent') is not False")]:
    gate('G16-'+label,'Hc.verify_terminal',expr,'test_hc_verify_terminal_each_readback_gate')
gate('G16-no-notify','Hc.run',"'--no-notify'",'test_hc_launch_never_injects_parent_notes',"'--notify'")
gate('G17-bound','Hc.publish','range(3)','test_hc_publication_conflict_bound_direct','range(4)')
gate('G17-version','Hc.publish',"current['version']",'test_document_connection_core_controller_and_cas_receiving_checks','0')
gate('G17-preserve','Hc.intent',"document_shape(value)",'test_hc_exact_labels_native_identity_and_cas',"dict(spaces=[])")
gate('G17-adopt','Hc.intent',"member['doc_pane'] = pid",'test_document_shapes_ownership_and_adopted_leaf',"member['doc_pane'] = 'invented-pane'")
gate('G18-timeout-readback','Hc.publish',"self.intent(actual['value'], group, member) == actual['value']",'test_hc_timeout_mismatch_stays_ambiguous','True')
gate('G18-size','document_shape',"len(compact(value).encode()) > DOC_LIMIT",'test_document_shapes_ownership_and_adopted_leaf')
gate('G18-shape','document_shape',"raise ValueError('unreadable herdr-app document shape')",'test_document_shapes_ownership_and_adopted_leaf',"return {'spaces':[]}")
gate('G18-ownership','Hc.intent',"raise ValueError('foreign/unreceipted terminal in owned space')",'test_document_shapes_ownership_and_adopted_leaf','return value')
gate('G24-provider','resolve_helper_caller',"'COS_CALLER_CONTEXT' in os.environ",'test_helper_fixed_provider_and_no_copied_proof')
gate('G24-fixed-path','_helper_resolver',"Path(pwd.getpwuid(os.getuid()).pw_dir) / '.agents/skills/herdr/caller-context.py'",'test_helper_fixed_provider_and_no_copied_proof',"Path('/copied/proof.py')")
gate('G24-verified','resolve_helper_caller',"not isinstance(proof, dict) or proof.get('verified') is not True",'test_helper_fixed_provider_and_no_copied_proof')
gate('G24-method','resolve_helper_caller',"mode == 'resolve' and proof.get('method') not in {'foreground-ancestry','foreground-resume-session','hc-foreground-ancestry'}",'test_helper_fixed_provider_and_no_copied_proof')
gate('G25-action','authorize_helper_caller',"action not in {'helper-open','helper'}",'test_delegation_is_helper_only_and_visual_is_allocator_owned')
gate('G25-issuer','issue_helper_authority',"proof_owner(proof) != task['owner']",'test_worker_cannot_issue_controller_authority_even_with_inconsistent_hc_owner_field')
for label,expr in [('state',"task['state'] not in {'starting', 'running'}"),('end',"attempt.get('ended_at')"),
                  ('settled',"task.get('worker_settled')"),('attempt',"number != attempt['number']"),('nonce',"nonce != attempt.get('nonce')")]:
    gate('G26-'+label,'current_attempt',expr,'test_helper_current_attempt_each_condition' if label in {'state','end','settled'} else 'test_helper_stale_attempt_nonce_and_no_legacy_downgrade')
for label,expr in [('task',"member.get('task_id') != task['id']"),('attempt',"member.get('attempt') != attempt['number']"),
                  ('role',"member.get('role') != 'worker'"),('provenance',"group['creator_owner'] != member['creator_owner']"),
                  ('membership',"len(matches) != 1 or any(matches[0].get(key) != member.get(key) for key in ('task_id','attempt','role','creator_owner','target','generation','pane','terminal_id','creation_receipt','creation_sha256','native_receipt','native_sha256'))")]:
    gate('G27-'+label,'verify_attempt_worker',expr,'test_worker_receipt_task_attempt_role_and_group_association')
gate('G28-audit-receipt','HelperAuthorization.audit','self.worker_receipt','test_delegated_placed_worker_and_controller_share_group','None')
gate('G26-preflight-order','authorize_helper_caller',"if getattr(args,'attempt_number',None) is not None or getattr(args,'nonce',None) is not None:\n    current_attempt(task,args,required=False)",'test_helper_stale_attempt_nonce_and_no_legacy_downgrade','pass')
gate('G28-downgrade','helper_authority',"validate_record(root, receipt_adapter(member['target']), member)",'test_helper_stale_attempt_nonce_and_no_legacy_downgrade','None')
for field in ['pane','terminal_id','workspace_id','tab_id']:
    fields=tuple(f for f in ['pane','terminal_id','workspace_id','tab_id'] if f!=field)
    gate('G29-'+field,'verify_attempt_worker',"('pane','terminal_id','workspace_id','tab_id')",'test_helper_native_worker_fields_and_exact_proof',repr(fields))
for label,expr in [('created',"worker.get('core_id') != member.get('core_id') or worker.get('created_ms') != member.get('created_ms')"),
                  ('name',"worker.get('name') != attempt.get('agent')"),('kind',"target['route'] == 'herdr1' and worker.get('kind') != attempt['kind']"),
                  ('harness',"worker.get('foreground',{}).get('program') != attempt['kind']"),
                  ('labels',"worker.get('labels', {}).get(key) != value"),
                  ('process',"not allow_recovery and (worker.get('launch',{}).get('argv_sha256') != process_facts(raw.get('argv'))['argv_sha256'] or worker.get('pid') != member.get('pid'))")]:
    gate('G29-'+label,'verify_attempt_worker',expr,'test_helper_native_worker_fields_and_exact_proof')
for label,expr in [('hc-method',"proof.get('method') != 'hc-foreground-ancestry'"),('namespace',"proof.get('server') != target['session']"),
                  ('address',"proof.get('terminal_id') != worker['pane']"),('owner',"proof.get('owner') != 'hc:'+target['session']+'#'+worker['pane']"),
                  ('session',"proof.get('session') != target['session']"),('socket',"proof.get('socket') != target['socket_or_core']"),
                  ('pane',"proof.get('pane_id') != worker.get('native_pane')")]:
    gate('G30-'+label,'verify_attempt_worker',expr,'test_helper_native_worker_fields_and_exact_proof')
gate('G31-owner','authorize_helper_caller',"getattr(args,'owner',None) != task['owner']",'test_helper_stale_attempt_nonce_and_no_legacy_downgrade')
gate('G31-controller','same_controller',"snapshot_identity(expected) != snapshot_identity(actual)",'test_helper_recheck_each_mutable_authority_and_native_identity')
gate('G32-attestation','helper_authority',"raise ValueError('legacy worker needs a current controller helper-delegate attestation')",'test_delegated_legacy_requires_controller_attestation',"return 'placement', None, {}")
for label,expr in [('version',"body.get('version') != 1"),('purpose',"body.get('purpose') not in {'helper-allocation','worker-allocation'}"),
                  ('task',"body.get('task_id') != task['id']"),('attempt',"body.get('attempt') != attempt['number']"),
                  ('nonce',"body.get('nonce') != attempt['nonce']"),('issuer',"body.get('issuer_owner') != task['owner']"),
                  ('epoch',"body.get('owner_epoch') != owner_epoch(task)"),('group',"body.get('group_key') != group_key(task['owner'], body['target'])"),
                  ('operations',"body.get('allowed_operations') != ['helper-open','helper']")]:
    gate('G33-'+label,'helper_authority',expr,'test_attestation_each_binding_and_active_reference')
gate('G33-active-reference','HelperAuthorization.recheck',"source != self.authority_source or reference != self.reference or body != self.body",'test_attestation_each_binding_and_active_reference')
gate('G34-owner-epoch','owner_epoch',"[entry['handoff'] for entry in task.get('history', []) if 'handoff' in entry]",'test_attestation_owner_epoch_away_and_back_and_no_environment_dump','[]')
gate('G34-implicit','helper_authority',"attempt.get('creator_owner') != task['owner'] or attempt.get('owner_epoch') != owner_epoch(task) or member.get('creator_owner') != task['owner']",'test_implicit_authority_each_creator_epoch_condition')
gate('G34-no-wall-clock-expiry','helper_authority','return source, reference, body','test_delegated_legacy_requires_controller_attestation',"return (source,reference,body) if (datetime.now(timezone.utc)-datetime.fromisoformat(body.get('issued_at',datetime.now(timezone.utc).isoformat()))).total_seconds()<86400 else (_ for _ in ()).throw(ValueError('extra wall-clock expiry'))")
gate('G35-current','HelperAuthorization.recheck',"task['owner'] != self.owner or owner_epoch(task) != self.epoch or attempt['number'] != self.attempt or attempt['nonce'] != self.nonce",'test_recheck_pins_original_owner_attempt_nonce_epoch')
gate('G35-herdr-boundary','Herdr.before_mutation',"context.recheck()",'test_recheck_after_allocator_proof_at_each_native_boundary','None')
gate('G35-hc-boundary','Hc.before_mutation',"context.recheck()",'test_recheck_after_allocator_proof_at_each_native_boundary','None')
gate('G36-verify','resolve_helper_caller',"'verify' if mode == 'visual' else 'resolve'",'test_delegation_is_helper_only_and_visual_is_allocator_owned',"'resolve'")
gate('G36-hc','authorize_helper_caller',"getattr(args, 'caller_proof', 'resolve') == 'visual' and target['route'] == 'hc'",'test_visual_failures_hc_exclusion_and_explicit_ordinal')
gate('G37-association','validate_binding',"member.get('task_id')!=task['id'] or member.get('attempt')!=task['attempts'][-1]['number'] or member.get('role')!=('helper' if kind is not None else 'worker')",'test_helper_registration_each_allocation_association')
gate('G38-ordinal','authorize_helper_caller',"getattr(args, 'ordinal', None) is None and action == 'helper-open'",'test_visual_failures_hc_exclusion_and_explicit_ordinal')
gate('G38-payload','open_allocation',"record is not None and record.get('helper_request') != requested",'test_controller_helper_before_binding_and_retry_payload_match')
gate('G38-recipe','launch_recipe',"not approval or approval.get('path') != str(path) or approval.get('sha256') != hashlib.sha256(raw).hexdigest() or approval.get('kind') != kind or approval.get('agent_name') != name",'test_hc_recipe_each_preflight_binding')
gate('G39-ledger','ledger_reconciled',"not received and not settled",'test_displaced_reconcile_each_gate_and_absent_active_attempt')
gate('G39-every-attempt','displaced_inventory',"ledger_reconciled(root,member)",'test_displaced_reconcile_each_gate_and_absent_active_attempt','None')
gate('G39-generation','reconcile_container',"group['generation']!=args.generation",'test_displaced_reconcile_each_gate_and_absent_active_attempt')
gate('G39-evidence','validate_reconciliation',"hashlib.sha256(read_bytes(evidence['path'])).hexdigest()!=evidence['sha256']",'test_displaced_reconcile_each_gate_and_absent_active_attempt')


for label,expr in [('path',"approval.get('path') != str(path)"),('hash',"approval.get('sha256') != hashlib.sha256(raw).hexdigest()"),('kind',"approval.get('kind') != kind"),('name',"approval.get('agent_name') != name")]:
    gate('G38-recipe-'+label,'launch_recipe',expr,'test_hc_recipe_each_preflight_binding')
gate('G33-reference-path','read_reference',"not isinstance(reference, dict) or reference.get('path') != str(expected)",'test_authority_reference_and_worker_receipt_each_condition')
gate('G33-reference-hash','read_reference',"hashlib.sha256(raw).hexdigest() != reference.get('sha256')",'test_authority_reference_and_worker_receipt_each_condition')
gate('G33-controller-owner','helper_authority',"body.get('controller', {}).get('owner') != task['owner']",'test_authority_reference_and_worker_receipt_each_condition')
gate('G33-worker-receipt','helper_authority',"member is not None and body.get('worker_receipt') != {'path':member['creation_receipt'], 'sha256':member['creation_sha256']}",'test_authority_reference_and_worker_receipt_each_condition')
for label,expr in [('group-target',"group['target'] != target"),('group-key',"group['key'] != group_key(group['creator_owner'], target)"),('member-target',"member.get('target') != target"),('bound-pane',"member.get('pane') != attempt['pane']")]:
    gate('G28-'+label,'verify_attempt_worker',expr,'test_worker_receipt_target_generation_and_group_provenance')
for label,expr in [('route',"route != target['route']"),('session',"session != target['session']"),('machine',"machine != target['machine_id']")]:
    gate('G30-request-'+label,'requested_target',expr,'test_requested_helper_target_and_worker_endpoint_exclusions')
gate('G30-socket-override','target_native',"'HC_SOCKET' in os.environ",'test_requested_helper_target_and_worker_endpoint_exclusions')
for field in ['owner','attempt','nonce','epoch']:
    expression={'owner':"task['owner'] != self.owner",'attempt':"attempt['number'] != self.attempt",'nonce':"attempt['nonce'] != self.nonce",'epoch':"owner_epoch(task) != self.epoch"}[field]
    gate('G35-pin-'+field,'HelperAuthorization.recheck',expression,'test_recheck_pins_original_owner_attempt_nonce_epoch')


for label,expr in [('creator',"group['creator_owner']!=args.owner"),
                  ('target',"group['target']!=backend.target"),('state',"group['state']!='displaced'"),
                  ('contained-evidence',"not evidence.is_absolute() or not evidence.is_relative_to(Path(root))")]:
    gate('G39-'+label,'reconcile_container',expr,'test_displaced_reconcile_each_gate_and_absent_active_attempt')
for label,expr in [('terminal',"agent.get('terminal_id')!=member['terminal_id']"),('kind',"agent.get('agent')!=member.get('observed_kind',member['kind'])"),
                  ('name',"agent.get('name')!=member.get('observed_agent_name',member.get('agent_name'))"),
                  ('settled',"agent.get('agent_status') not in {'idle','done'}"),('hc-created',"member.get('core_id')!=backend.target['socket_or_core'] or item.get('address')!=member['pane'] or item.get('created_ms')!=member['created_ms']"),
                  ('hc-settled',"item.get('name')!=member['agent_name'] or (status not in {'idle','done'} and not plain_shell)")]:
    gate('G39-native-'+label,'displaced_inventory',expr,'test_displaced_native_identity_each_field_and_complete_hc_inventory')
gate('G13-hc-discovery','Hc.inventory',"listed.get('hidden_finished') != 0 or any(m.get('state') != 'connected' for m in listed.get('machines', []))",'test_displaced_native_identity_each_field_and_complete_hc_inventory')
for label,expression in [('address',"detail.get('address') != address"),('created',"type(detail.get('created_ms')) is not int"),
                         ('labels',"not isinstance(detail.get('labels'), dict)"),('state',"detail.get('state') != terminal.get('state')")]:
    gate('G13-hc-native-'+label,'Hc.inventory',expression,'test_hc_terse_listing_requires_each_exact_native_get')
gate('G04-hc-native-space-label','new_group',"terminal['labels'].get('herdr.space') == group['workspace_id']",'test_hc_unpublished_foreign_space_label_blocks_anchor_creation')
for field in ['herdr.space','herdr.tab','cos.owner','cos.allocation']:
    gate('G16-label-'+field,'Hc.verify_terminal',"member['labels'].items()",'test_hc_verify_terminal_each_readback_gate',f"[(k,v) for k,v in member['labels'].items() if k!={field!r}]")
    gate('G29-label-'+field,'verify_attempt_worker',"member['labels'].items()",'test_helper_native_worker_fields_and_exact_proof',f"[(k,v) for k,v in member['labels'].items() if k!={field!r}]")


gate('G17-rpc-core','Hc.attest_connection',"hello['core']['id'] != self.target['socket_or_core']",'test_document_connection_core_controller_and_cas_receiving_checks')
gate('G17-rpc-controller','Hc.attest_connection',"controller.get('address') != self.controller",'test_document_connection_core_controller_and_cas_receiving_checks')
gate('G17-rpc-state','Hc.attest_connection',"controller.get('state') != 'live'",'test_document_connection_core_controller_and_cas_receiving_checks')
gate('G17-duplicate','document_shape',"address in terminals",'test_document_shapes_ownership_and_adopted_leaf')
gate('G17-selection','Hc.intent',"space['name'] = space_name(group)",'test_hc_exact_labels_native_identity_and_cas',"space['name'] = space_name(group); value['selection']=group['workspace_id']")


gate('G39-foreign','displaced_inventory',"any(item.get('terminal_id') not in known for item in space['panes'])",'test_displaced_native_identity_each_field_and_complete_hc_inventory')
gate('G39-hidden','displaced_inventory',"isinstance(backend,Hc) and any(item.get('state')=='live' and item.get('labels',{}).get('herdr.space')==group['workspace_id'] and item.get('address') not in known for item in inventory['terminals'].values())",'test_displaced_native_identity_each_field_and_complete_hc_inventory')


gate('G17-reread','Hc.publish',"current = reader.request('doc.get', {'name': 'herdr-app'})",'test_document_connection_core_controller_and_cas_receiving_checks',"current = getattr(self,'stale_document',None) or reader.request('doc.get', {'name':'herdr-app'}); self.stale_document=current")
gate('G17-recheck','Hc.publish',"self.before_mutation()",'test_recheck_after_allocator_proof_at_each_native_boundary','None')
gate('G17-document-name','Hc.publish',"connection.request('doc.set', dict(name='herdr-app', version=current['version'], value=candidate))",'test_document_connection_core_controller_and_cas_receiving_checks',"connection.request('doc.set', dict(name='foreign',version=current['version'],value=candidate))")
gate('G18-rpc-size','Connect.request',"len(self.buffer) + len(chunk) > LIMIT",'test_connect_newline_protocol_namespace_and_bounds')
gate('G18-native-size','native',"len(data) > LIMIT",'test_native_cli_response_is_bounded_before_use')


C='cookbooks/claude-code/files/skills/chief-of-staff/'
P='test_worker_placement.PlacementTest.'
# Since M8 (#1456) the envelope-present branch is a block that also queues the envelope to the
# ledger; the doorbell goes at its head, so it fires in every mode, before the ledger call and return.
text_gate('G19-hook','cookbooks/claude-code/files/hooks/cos-worker-stop-notify.rb',
    '  if envelope_ready?(envelope)\n',
    '  if envelope_ready?(envelope)\n    system("herdr", "--session", ENV["COS_CONTROLLER_SESSION"].to_s, "agent", "prompt", ENV["COS_CONTROLLER_PANE"].to_s, "doorbell")\n',
    P+'test_actual_hook_and_brief_preserve_receiving_input')
text_gate('G19-brief',C+'references/brief.md',
    '  --text "<one or two sentences; name the report or question file>" [--on <who>] [--step <i>/<n>]',
    '  --text "<one or two sentences; name the report or question file>" [--on <who>] [--step <i>/<n>]\nhc send "$COS_CONTROLLER_PANE" doorbell',
    P+'test_actual_hook_and_brief_preserve_receiving_input')
gate('G19-profile-env','sanitized',"key not in CONTROLLER_ENV and not key.startswith('COS_')",'test_launch_environment_strips_inherited_and_profile_controller_targets','True')
gate('G19-native-unset','sanitized',"list(dict.fromkeys([*env_unset, *sorted(CONTROLLER_ENV)]))",'test_launch_environment_strips_inherited_and_profile_controller_targets','env_unset')
gate('G19-command-env','run',"key not in placement.CONTROLLER_ENV",'test_launch_environment_strips_inherited_and_profile_controller_targets','True','tasks_impl.py')
gate('G19-command-unset','run',"list(dict.fromkeys([*plan[\"env_unset\"], *sorted(placement.CONTROLLER_ENV)]))",'test_launch_environment_strips_inherited_and_profile_controller_targets',"plan['env_unset']",'tasks_impl.py')
for route,file,native_wait,replaced_wait in [('herdr',C+'references/herdr1-route.md','result=$(herdr --session "$s" agent wait "$worker" --until blocked --timeout 15000 2>&1)','result=$(herdr --session "$s" agent wait "$worker" --until blocked --timeout 600000 2>&1)'),
                                           ('hc',C+'references/hc-route.md','hc wait --json "$worker" --timeout 15','hc wait --json "$worker" --timeout 600')]:
    text_gate('G20-'+route+'-inbox',file,'then why=inbox; return 0; fi','then :; fi',P+'test_actual_file_aware_watches')
    text_gate('G20-'+route+'-envelope',file,'[ -f "$envelope" ] && [ ! -L "$envelope" ] && { why=envelope; return 0; }','false && { why=envelope; return 0; }',P+'test_actual_file_aware_watches')
    text_gate('G20-'+route+'-bound',file,native_wait,replaced_wait,P+'test_actual_file_aware_watches')
gate('G21-watches','summary',"[('worker', last), *[('helper', h) for h in last.get('helpers', [])]]",'test_handoff_preserves_creator_receipts_and_lists_each_inherited_watch',"[('worker',last)]",'takeover.py')
GATES[-1]['test']='test_takeover.TakeoverTest.test_handoff_preserves_creator_receipts_and_lists_each_inherited_watch'
text_gate('G21-creator',C+'scripts/placement.py',"group['supervisor_owner'] = successor","group['supervisor_owner'] = successor; group['creator_owner'] = successor",'test_takeover.TakeoverTest.test_handoff_preserves_creator_receipts_and_lists_each_inherited_watch')
text_gate('G22-machine',C+'references/remote.md','worker-open "$task" --owner "$owner" --herdr-session "$remote_session" --machine "$machine" --remote-cwd "$remote_dir"','worker-open "$task" --owner "$owner" --herdr-session "$remote_session" --remote-cwd "$remote_dir"','test_remote_dispatch.RemoteDispatchTest.test_document_allocator_reuses_saved_target_and_controller_helpers')
text_gate('G22-per-task',C+'references/remote.md','python3 "$ledger" worker-open "$task" --owner "$owner" --herdr-session "$remote_session" --machine "$machine" --remote-cwd "$remote_dir" > "$local_dir/open-$attempt.json"','herdr --machine "$machine" workspace create --cwd "$remote_dir" --label "$worker" --no-focus > "$local_dir/open-$attempt.json"','test_remote_dispatch.RemoteDispatchTest.test_document_allocator_reuses_saved_target_and_controller_helpers')
text_gate('G23-distribution','cookbooks/claude-code/chief-of-staff-skill.rb',' scripts/placement.py ',' ',P+'test_exact_distribution_includes_allocator')
text_gate('G23-board-escape',C+'scripts/board.rb',r'JSON.generate(data).gsub("<", "\\u003c").gsub(">", "\\u003e").gsub("&", "\\u0026")','JSON.generate(data)','test_board.PlacementBoardTest.test_safe_placement_facts_band_and_legacy')
text_gate('G23-board-read',C+'scripts/board.rb','read_json(store.root_file("worker-spaces.json"), LIMITS[:placement])','JSON.parse(File.read(store.root_file("worker-spaces.json")))','test_board.PlacementBoardTest.test_invalid_registry_is_bounded_and_never_runs_native_tools')
gate('R01-remote-hc-observe','run','remote_hc_binding(attempt)','test_hc_remote_branch_and_exact_start_cwd','False','tasks_impl.py')
GATES[-1]['test']='test_tasks.RemoteHcObserveTest.test_hc_remote_branch_and_exact_start_cwd'
# 2026-12-08 t52: a lease expiring during `hc run` finishes only that start; an unpublished
# start never displaces its group; recover-start acts only on receipt-bound identity.
gate('L01-expired-lease-after-start','start_consumed_lease',"started and start.get('state') == 'started' and attempt.get('native_started') is True",'test_hc_lease_expiry_during_native_run_finishes_the_same_start','True','tasks_impl.py')
gate('L02-expired-lease-before-run','start_consumed_lease',"member.get('state') != 'started' or not member.get('creation_receipt')",'test_hc_lease_expiry_before_native_run_releases_the_member','False','tasks_impl.py')
gate('G09-unpublished','relocated',"isinstance(backend, Hc) and item.get('workspace_id') is None and item.get('tab_id') is None",'test_unpublished_hc_start_does_not_displace_its_group')
gate('R02-recovery-intent-hash','recover_hc_start',"hashlib.sha256(raw).hexdigest() != reference.get('sha256')",'test_hc_start_recovery_publishes_idle_worker_with_receipts')
gate('R02-recovery-registry','recover_hc_start',"{k: v for k, v in matches[0].items() if k not in progress} != {k: v for k, v in member.items() if k not in progress}",'test_hc_start_recovery_publishes_idle_worker_with_receipts')
gate('R02-recovery-drift','recover_hc_start',"group.get('drift') != unpublished",'test_hc_start_recovery_publishes_idle_worker_with_receipts')
gate('R02-recovery-status','recover_hc_start',"status not in RECOVERABLE_HC_STATUS",'test_hc_start_recovery_publishes_idle_worker_with_receipts')
gate('R02-recovery-argv','recover_hc_start',"launch['argv']",'test_hc_start_recovery_publishes_idle_worker_with_receipts',"hc_worker_foreground(backend, member)['argv']")
gate('R02-recovery-predates','recover_hc_start',"int(proof['start_identity']) <= intent['intent_boot_ticks']",'test_hc_start_recovery_publishes_idle_worker_with_receipts')
gate('R02-recovery-terminal','recover_hc_start',"terminal = backend.verify_terminal(member)",'test_hc_start_recovery_releases_group_of_finished_terminal_only',"terminal = backend.call('get', '--json', member['pane'])")
gate('R03-renew-unstarted-hc','run',"placement.unstarted_hc_reservation(root, task, attempt)",'test_hc_reserved_allocation_without_group_renews_its_selection','False','tasks_impl.py')
gate('P01-relinked-current','verify_hc_started_attempt',"identity.get('native_executable') != resolve_program_path(launch['argv'][0], search_path=search_path, cwd=launch.get('cwd'))",'test_hc_started_worker_survives_a_native_update_of_its_program')
gate('P02-frozen-program-name','attest_live_process',"frozen_start and program == expected_argv[0]",'test_hc_started_worker_survives_a_native_update_of_its_program','frozen_start')
# Review 17ff51f3bc334e96 (X01-X21): every remaining gate of the lease, the unpublished-member
# exemption, the reserved-allocation renewal and recover-start has its own killing test.
LEASE='test_expired_lease_covers_only_the_start_it_journaled'
gate('X01-lease-reservation-source','start_consumed_lease',"saved.get('reservation') != {'attempt': attempt.get('number'), 'nonce': attempt.get('nonce')} or (saved.get('source') or {}).get('sha256') != start.get('selection_source_sha256')",LEASE,'False','tasks_impl.py')
gate('X02-lease-token-hash','start_consumed_lease',"token_hash is None or token_hash != start.get('intent_token_sha256')",LEASE,'False','tasks_impl.py')
gate('X03-lease-intent-window','start_consumed_lease',"issued <= intent_at.timestamp() < expires",LEASE,'True','tasks_impl.py')
gate('X04-verify-60s-cap','verify_current_selection',"old['expires_at'] <= old['issued_at'] + 60",'test_expired_lease_fallback_keeps_the_sixty_second_cap','True','tasks_impl.py')
RESERVED='test_hc_reserved_allocation_renewal_requires_its_unstarted_proof'
gate('X05-unstarted-always','run',"not placement.unstarted_hc_reservation(root, task, attempt)",RESERVED,'False','tasks_impl.py')
gate('X06-unstarted-lineage','unstarted_hc_reservation',"len(relevant) == 1 and relevant[0].get('kind') == 'allocation_intent' and relevant[0].get('task_id') == task['id'] and relevant[0].get('attempt') == attempt['number'] and relevant[0].get('nonce') == attempt.get('nonce')",RESERVED,'True')
PLACELESS='test_only_an_hc_terminal_without_any_place_is_not_relocated'
gate('X07-placeless-space','relocated',"item.get('workspace_id') is None",PLACELESS,'True')
gate('X08-placeless-tab','relocated',"item.get('tab_id') is None",PLACELESS,'True')
FORGED='test_hc_start_recovery_refuses_forged_scope_or_journal'
gate('X09-recover-lineage-order','recover_hc_start',"not entries.index(allocations[0]) < entries.index(intents[0])",FORGED)
gate('X10-recover-launch-binding','recover_hc_start',"hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != binding.get('sha256') or hashlib.sha256(compact(launch).encode()).hexdigest() != binding.get('recipe_sha256')",FORGED)
SPACE='test_hc_start_recovery_refuses_controller_space_and_listed_or_published_finished_terminal'
gate('X11-recover-controller-space','recover_hc_start',"group['workspace_id'] in controller_spaces(root, backend, inventory)",SPACE)
gate('X12-recover-pane-in-document','recover_hc_start',"publication == 'not-started' and member['pane'] in inventory['panes']",SPACE)
gate('X13-recover-recheck-ledger','recover_hc_start',"current.get('owner') != task['owner'] or owner_epoch(current) != owner_epoch(task) or latest.get('number') != attempt['number'] or latest.get('nonce') != attempt['nonce'] or latest.get('placement') != member or latest.get('native_start') != start",'test_hc_start_recovery_rechecks_its_ledger_before_publication')
# The ledger is read again before the document write and, on every path, before the start receipt.
RECHECK="        recheck_ledger()\n        start_doc = {"
LEDGER=P+'test_hc_start_recovery_rechecks_its_ledger_before_publication'
text_gate('X13-recheck-before-write',C+'scripts/placement.py',"            backend.dispatch_recheck = recheck\n","",LEDGER)
text_gate('X13-recheck-without-tab',C+'scripts/placement.py',RECHECK,RECHECK.replace('recheck_ledger()',"if result['layout'] == 'placed': recheck_ledger()"),LEDGER)
text_gate('X13-recheck-arrived-tab',C+'scripts/placement.py',RECHECK,RECHECK.replace('recheck_ledger()',"if result['layout'] == 'absent': recheck_ledger()"),
          P+'test_timed_out_publication_is_recovered_only_in_its_own_place')
gate('X14-recover-restore-condition','restore_reservation',"selection.get('reservation') in (None, reservation)",FORGED,'True')
gate('X15-recover-intent-scope','recover_hc_start',"any(intent.get(key) != value for key, value in wanted.items())",FORGED)
gate('X16-recover-finished-unpublished','recover_hc_start',"terminal.get('state') == 'finished' and publication == 'not-started'",SPACE,"terminal.get('state') == 'finished'")
gate('X17-recover-task-state','recover_hc_start',"task.get('state') not in {'starting', 'running', 'needs-user'}",FORGED)
gate('X18-recover-start-state','recover_hc_start',"start.get('state') not in {'intent', 'unknown'} or bool(attempt.get('start_unknown')) != ambiguous",FORGED)
text_gate('X19-recover-attest-after-publish',C+'scripts/placement.py',"        if attest() != process:\n            raise ValueError('recovery process changed during publication')\n",'',P+'test_hc_start_recovery_reattests_the_process_after_publication')
gate('X20-recover-group-reconciliation','recover_hc_start',"group is None or group.get('generation') != member.get('generation') or group.get('reconciliation')",FORGED,'group is None')
gate('X21-recover-placement-drift','recover_hc_start',"attempt.get('placement_drift') not in (None, unpublished)",FORGED)


gate('G01-controller-socket','Herdr.inventory',"not self.machine and ('socket: '+self.target['socket_or_core']) not in status.splitlines()",'test_herdr_inventory_rechecks_controller_socket')
gate('G10-bypass-receipt','validate_binding','validate_record(root, backend, member)','test_binding_checks_actual_receipt_and_rebind_is_refused','None')
text_gate('G10-call-bind-rebind',C+'references/remote.md','python3 "$ledger" bind "$task" --owner "$owner" --pane "$qualified" --terminal-id "$terminal"','python3 "$ledger" bind "$task" --rebind --evidence mutation --owner "$owner" --pane "$qualified" --terminal-id "$terminal"','test_remote_dispatch.RemoteDispatchTest.test_document_allocator_reuses_saved_target_and_controller_helpers')
gate('G18-retry-native-run','Hc.run','response = self.call(*args)','test_native_lost_response_never_retries_run',"try:\n            response = self.call(*args)\n        except ValueError:\n            response = self.call(*args)")
text_gate('G21-rewrite-pane',C+'scripts/placement.py',"group['supervisor_owner'] = successor","group['supervisor_owner'] = successor; found[0]['pane'] = 'rewritten-pane'",'test_worker_placement.PlacementTest.test_handoff_never_rewrites_panes_or_uses_focus')
text_gate('G21-owner-from-focus',C+'scripts/placement.py',"group['supervisor_owner'] = successor", "_space=next(s for s in native(['herdr','--session',group['target']['session'],'workspace','list'])['result']['workspaces'] if s.get('focused')); _pane=next(p for p in native(['herdr','--session',group['target']['session'],'pane','list','--workspace',_space['workspace_id']])['result']['panes'] if p.get('focused')); group['supervisor_owner'] = task['owner'].rpartition('#')[0]+'#'+_pane['pane_id']",'test_worker_placement.PlacementTest.test_handoff_never_rewrites_panes_or_uses_focus')
gate('G13-hidden-hc','containers',"if hidden:\n    raise ValueError('foreign/unreceipted terminal outside document')",'test_preview_hidden_hc_and_foreground_are_refused','pass')
gate('G13-foreground-pid','Herdr.anchor_ok',"foreground[0].get('pid') != process['shell_pid']",'test_preview_hidden_hc_and_foreground_are_refused')
gate('G13-foreground-program','Herdr.anchor_ok',"Path(foreground[0].get('argv', [''])[0]).name not in {'sh', 'bash', 'zsh', 'fish', 'nu'}",'test_preview_hidden_hc_and_foreground_are_refused')
gate('G13-hc-foreground-program','Hc.anchor_ok',"Path(item.get('foreground', {}).get('program') or item.get('foreground', {}).get('argv', [''])[0]).name not in {'sh', 'bash', 'zsh', 'fish', 'nu'}",'test_preview_hidden_hc_and_foreground_are_refused')
gate('G13-unretired-member','containers',"if member.get('state')!='retired':\n    ledger_reconciled(root,member)",'test_preview_refuses_moved_or_unsettled_members','pass')
gate('G05-zero-effect','discard_empty_intent',"not before or (before != current and not group.get('pre_dispatch_refused'))",'test_partial_rejected_create_never_retries')
gate('G05-session-fingerprint','inventory_fingerprint',"group is not None and group.get('pre_create_inventory_scope') == 'intent-v1'",'test_rejected_intent_recovery_ignores_unrelated_session_changes')

gate('G32-unlabeled-controller','authorize_helper_caller',"(attempt.get('placement') or {}).get('workspace_id') is not None",'test_delegated_legacy_requires_controller_attestation','True')
gate('G13-member-anywhere','containers',"any(item.get('terminal_id',item.get('address'))==member['terminal_id'] and item.get('state')!='finished' for item in native_members)",'test_preview_refuses_moved_or_unsettled_members')
gate('G13-hc-foreground-pid','Hc.anchor_ok',"item.get('foreground', {}).get('pid') != item.get('pid')",'test_preview_hidden_hc_and_foreground_are_refused')
gate('D3-root-alias','default_root',"Path(state).expanduser().resolve()",'test_symlinked_cos_state_dir_remains_compatible',"Path(state).expanduser().absolute()",'ledger_store.py')

gate('G05-unacknowledged','discard_empty_intent',"not group.get('creation_rejected')",'test_empty_timeout_remains_ambiguous')
gate('G05-pre-dispatch','discard_empty_intent',"group.get('pre_dispatch_refused')",'test_pre_dispatch_refusal_does_not_poison_target')
gate('G05-acknowledged','native',"NativeRejected if acknowledged else ValueError",'test_native_rejection_requires_acknowledgement','ValueError')
gate('G05-settle-owner','settle_ambiguous_group',"not group or group['creator_owner']!=args.owner or args.group_key!=group['key'] or group['key']!=group_key(args.owner,backend.target)",'test_ambiguous_group_settle_refuses_wrong_identity_and_evidence')
gate('G05-settle-ambiguous','settle_ambiguous_group',"group['target']!=backend.target or group['generation']!=args.generation or group['state']!='ambiguous'",'test_ambiguous_group_without_side_effect')
gate('G05-settle-receipt','settle_ambiguous_group',"any(item.exists() or item.is_symlink() for item in (path,path.with_suffix('.native.json')))",'test_ambiguous_group_settle_refuses_saved_creation_receipt')
gate('G05-settle-quiet','settle_ambiguous_group',"isinstance(ambiguous_at,(int,float)) and clock()-ambiguous_at<SETTLE_QUIET_SECONDS",'test_ambiguous_group_without_side_effect')
gate('G05-settle-evidence','settle_ambiguous_group',"not evidence.is_absolute() or not evidence.is_relative_to(Path(root))",'test_ambiguous_group_settle_refuses_wrong_identity_and_evidence')
gate('G05-settle-readback','settle_ambiguous_group',"intent_objects(backend.inventory(),group)",'test_ambiguous_group_settle_never_discards_created_group','[]')
gate('G05-settle-space','intent_objects',"any(space['native'].get(key)==group['name'] for key in ('label','name'))",'test_ambiguous_group_settle_never_discards_created_group')
gate('G05-settle-terminal','intent_objects',"item.get('name')==anchor['agent_name'] or (space_id is not None and labels.get('herdr.space')==space_id)",'test_ambiguous_group_settle_never_discards_created_group')

for label,expression in [('address',"response.get('address')!=item.get('address')"),
                         ('name',"response.get('name')!=item.get('name')"),
                         ('cwd',"response.get('cwd')!=item.get('cwd')"),
                         ('state',"response.get('state')!='live'")]:
    gate('G16-run-readback-'+label,'Hc.creation_facts',expression,'test_hc_run_and_native_receipts_are_independently_checked')
gate('G16-run-detail','Hc.creation_facts',"field in response and response[field]!=item.get(field)",'test_hc_run_and_native_receipts_are_independently_checked')
gate('G16-native-receipt-path','Hc.creation_facts',"member.get('native_receipt')!=str(path)",'test_hc_run_and_native_receipts_are_independently_checked')
text_gate('G16-native-receipt-hash',C+'scripts/placement.py',"item=check_receipt(dict(creation_receipt=str(path),creation_sha256=member.get('native_sha256')))","item=json.loads(read_bytes(path))",P+'test_hc_run_and_native_receipts_are_independently_checked')
gate('G16-native-creation-complete','Hc.capture_identity',"type(item.get('created_ms')) is not int or not item.get('pid')",'test_hc_capture_refuses_missing_creation_and_process_identity')


gate('G16-run-local-address','Hc.capture_identity',"not isinstance(address,str) or not re.fullmatch(r't[0-9a-z]+',address)",'test_hc_capture_refuses_nonlocal_or_missing_run_address')
gate('G18-publication-known','reconcile_publication',"member.get('publication_state')!='not-started'",'test_hc_unknown_publication_is_never_retried')
text_gate('G18-publication-checkpoint',C+'scripts/placement.py',"member['publication_state']='started'\n        save_registry(root,registry)","member['publication_state']='started'",P+'test_hc_publication_checkpoint_precedes_native_write')
gate('G18-publication-controller','reconcile_publication',"group['workspace_id'] in controller_spaces(root,backend,inventory)",'test_hc_known_publication_rechecks_controller_and_result')
gate('G18-publication-readback','reconcile_publication',"backend.intent(inventory['document'],group,member)!=inventory['document']",'test_hc_known_publication_rechecks_controller_and_result')


gate('G16-anchor-readiness','Hc.capture_identity',"member.get('role')=='anchor' and not (item.get('foreground') or {}).get('pid')",'test_hc_anchor_waits_for_native_foreground_readback')
gate('G16-anchor-deadline','Hc.capture_identity',"time.monotonic()>=deadline",'test_hc_anchor_readback_deadline_is_bounded')
gate('G18-registry-publication-state','open_allocation',"member['publication_state']=recorded_publication_state(group,member)",'test_hc_recovery_uses_publication_journal_over_stale_task','pass')
gate('G18-unique-publication-state','recorded_publication_state',"len(saved)!=1",'test_hc_publication_journal_requires_unique_member')
WRITE_CONNECTION="""            with self.connect() as connection:
                self.attest_connection(connection)
                try:
                    result = connection.request('doc.set', dict(name='herdr-app',"""
text_gate('G18-recheck-outside-deadline',C+'scripts/placement.py',WRITE_CONNECTION,
          WRITE_CONNECTION.replace('as connection:\n','as connection:\n                self.before_mutation()\n'),
          P+'test_slow_recheck_does_not_use_up_the_publication_deadline')

# A finished hc terminal is proven by its identity; its layout leaf may be gone but not elsewhere.
gate('G41-stopped-elsewhere','verify_hc_stopped_attempt',"relocated(backend, member, location or {})",'test_finished_hc_worker_settles_and_interrupts_after_its_leaf_vanished')
text_gate('G41-stopped-no-leaf',C+'scripts/placement.py',"if relocated(backend, member, location or {}):",
          "if (location or {}).get('tab_id') != member['tab_id']:",
          P+'test_finished_hc_worker_settles_and_interrupts_after_its_leaf_vanished')

# recover-start adopts only the process that worker-open proved right after `hc run` (review B1).
TWIN='test_hc_start_recovery_refuses_a_newer_twin_of_the_live_worker'
NO_PROOF='test_hc_start_recovery_without_a_process_proof_needs_the_owner'
PROOF='test_hc_process_proof_names_exactly_its_own_start'
TIMED_OUT='test_timed_out_publication_is_recovered_without_a_second_write_or_process'
gate('G42-proven-process','recover_hc_start',"process != proven",TWIN)
gate('G42-proven-process-timeout','recover_hc_start',"process != proven",'test_timed_out_publication_is_recovered_only_in_its_own_place')
gate('G42-proven-at-open','open_allocation',"process != proven",'test_worker_open_refuses_a_process_that_changed_during_publication')
gate('G42-proof-saved','open_allocation',"record_hc_process_proof(root, task, attempt, proven)",TWIN,'None')
text_gate('G42-proof-checkpoint',C+'scripts/placement.py',"            record_hc_process_proof(root, task, attempt, proven)\n            save_task(root, task)\n            save_registry(root, registry)\n",
          "            record_hc_process_proof(root, task, attempt, proven)\n",P+'test_worker_open_killed_after_the_process_proof_is_recovered')
gate('G42-proof-missing','recover_hc_start',"proven is None",NO_PROOF)
text_gate('G42-proof-missing-guess',C+'scripts/placement.py',"        proven = read_hc_process_proof(root, task, attempt)\n",
          "        proven = read_hc_process_proof(root, task, attempt) or attest()\n",P+NO_PROOF)
text_gate('G42-unproven-group',C+'scripts/placement.py',"if outcome != 'unproven' and group['state'] == 'displaced':","if group['state'] == 'displaced':",P+NO_PROOF)
text_gate('G42-unproven-drift',C+'scripts/placement.py',"    if outcome != 'unproven':\n        attempt.pop('placement_drift', None)","    if True:\n        attempt.pop('placement_drift', None)",P+NO_PROOF)
text_gate('G42-unproven-owner',C+'scripts/tasks_impl.py',"elif result['recovery']['outcome'] == 'unproven':\n            task['state'] = 'needs-user'\n","elif result['recovery']['outcome'] == 'unproven':\n",P+NO_PROOF)
gate('G42-proof-path','read_hc_process_proof',"reference.get('path') != str(creation_path(root, member).with_suffix('.process.json'))",PROOF)
gate('G42-proof-hash','read_hc_process_proof',"hashlib.sha256(raw).hexdigest() != reference.get('sha256')",PROOF)
gate('G42-proof-scope','read_hc_process_proof',"document != hc_process_proof_document(task, attempt, member, process)",PROOF)
# A publication that timed out is accepted but never repeated, and only where it belongs.
gate('G42-timeout-accepted','recover_hc_start',"member.get('publication_state') not in {'not-started', 'started'}",TIMED_OUT,"member.get('publication_state') != 'not-started'")
gate('G42-publication-known','recover_hc_start',"member.get('publication_state') not in {'not-started', 'started'}",FORGED)
gate('G42-timeout-not-repeated','recover_hc_start',"publication == 'started' and member['pane'] not in inventory['panes']",TIMED_OUT)
gate('G42-timeout-moved','recover_hc_start',"member['pane'] not in inventory['panes']",'test_timed_out_publication_is_recovered_only_in_its_own_place','True')
gate('G42-unpublished-is-published','recover_hc_start',"publication == 'started'",TWIN,'True')

# An hc start whose `hc run` answer was lost is adopted only from the one terminal, and the first process in it, that
# its journaled intent describes.
LOST='test_hc_recover_start_accepts_working_status_and_attested_lost_receipt'
LOST_SCOPE='test_hc_lost_receipt_recovery_refuses_a_changed_allocation_or_group'
text_gate('S01-working-accepted',C+'scripts/placement.py',"frozenset({'idle', 'done', 'working'})","frozenset({'idle', 'done'})",P+LOST)
gate('S02-lost-one-terminal','adopt_lost_hc_creation',"len(matches) != 1",LOST)
gate('S02-lost-created','attest_lost_hc_terminal',"item['created_ms'] < int(started.timestamp() * 1000)",LOST)
gate('S02-lost-predates','attest_lost_hc_terminal',"int(process['start_identity']) <= intent['intent_boot_ticks']",LOST)
gate('S02-lost-first-process','attest_lost_hc_terminal',"process['pid'] != item.get('pid')",LOST)
gate('S02-lost-argv','attest_lost_hc_terminal',"recipe['argv']",LOST,"hc_worker_foreground(backend, observed)['argv']")
gate('S02-lost-readback','attest_lost_hc_terminal',"hc_worker_foreground(backend, observed)",LOST,"backend.call('get', '--json', item['address'])['foreground']")
gate('S03-lost-group','adopt_lost_hc_creation',"group is None or group.get('generation') != member.get('generation') or group.get('state') != 'ready' or group.get('reconciliation') or group.get('drift')",LOST_SCOPE)
gate('S03-lost-registry','adopt_lost_hc_creation',"any(group['members'][places[0]].get(key) != value for key, value in member.items() if key != 'state')",LOST_SCOPE)
gate('S02-lost-binary','attest_lost_hc_terminal',"intent['native_executable']",LOST,"os.readlink('/proc/%d/exe' % hc_worker_foreground(backend, observed)['pid'])")
LOST_LAUNCH='test_hc_lost_receipt_recovery_refuses_a_changed_launch_before_it_writes'
LOST_CODEX='test_hc_lost_receipt_recovery_adopts_a_codex_worker_only_from_its_own_installation'
LOST_PLACE='test_hc_lost_receipt_recovery_refuses_a_placed_or_controller_terminal_before_it_writes'
gate('S02-lost-recipe','attest_lost_hc_terminal',"hashlib.sha256(compact(recipe).encode()).hexdigest() != intent['recipe_sha256']",LOST_LAUNCH)
gate('S02-lost-launch-file','attest_lost_hc_terminal',"hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != member['launch_binding'].get('sha256')",LOST_LAUNCH)
gate('S02-lost-codex','attest_lost_hc_terminal',"not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed",LOST_CODEX)
gate('S03-lost-status','adopt_lost_hc_creation',"status not in RECOVERABLE_HC_STATUS",LOST)
gate('S03-lost-controller-space','adopt_lost_hc_creation',"group['workspace_id'] in controller_spaces(root, backend, inventory)",LOST_PLACE)
gate('S03-lost-labels','adopt_lost_hc_creation',"allocator_labels(item['labels']) != member['labels']",LOST)
gate('S03-lost-document','adopt_lost_hc_creation',"backend.intent(inventory['document'], group, {**member, 'pane': item['address']})",LOST_PLACE)
gate('S03-lost-selection','unknown_hc_start_intent',"start.get('selection_source_sha256')",LOST_SCOPE,"intent.get('selection_source_sha256')")
gate('S03-lost-started','unknown_hc_start_intent',"[item for item in entries if item.get('kind') == 'start' and item.get('allocation_id') == member['allocation_id']]",LOST_SCOPE,'[]')
gate('S03-lost-native-start','adopt_lost_hc_creation',"member.get('role') != 'worker' or member.get('task_id') != task['id'] or member.get('attempt') != attempt['number'] or member['target'].get('machine_id') or attempt.get('native_started') or attempt['native_start'].get('receipt')",LOST_SCOPE)
gate('S03-lost-placed','adopt_lost_hc_creation',"item['address'] in inventory['panes']",LOST_PLACE)
gate('S03-lost-drift','adopt_lost_hc_creation',"attempt.get('placement_drift')",LOST_PLACE)
gate('S03-lost-other-receipt','same_receipt',"json.loads(raw) != document",LOST_SCOPE)
gate('S03-lost-stopped-run','same_receipt',"not path.exists()",'test_hc_lost_receipt_recovery_finishes_after_a_stop_at_any_save','True')

# A lost herdr1 start is recovered only as the process its journaled intent describes, in its receipted pane and shell.
AGY='test_herdr1_recover_start_adopts_live_agy_worker_after_start_unknown'
HERDR1_SCOPE='test_herdr1_recover_start_refuses_another_scope_or_journal'
gate('S04-herdr1-policy','recover_herdr1_start',"task.get('quota_policy') != 'auto-v1'",HERDR1_SCOPE)
gate('S04-herdr1-task-state','recover_herdr1_start',"task.get('state') not in {'starting', 'running', 'needs-user'}",HERDR1_SCOPE)
gate('S04-herdr1-unknown','unknown_herdr1_start',"not attempt.get('start_unknown')",HERDR1_SCOPE)
gate('S04-herdr1-start-state','unknown_herdr1_start',"start.get('state') != 'unknown'",HERDR1_SCOPE)
gate('S04-herdr1-member-state','unknown_herdr1_start',"member.get('state') != 'ready'",HERDR1_SCOPE)
gate('S04-herdr1-epoch','unknown_herdr1_start',"started_owner_epoch(task, attempt) != owner_epoch(task)",HERDR1_SCOPE)
gate('S04-herdr1-intent-scope','unknown_herdr1_start',"any(journal[2].get(key) != value for key, value in wanted.items())",HERDR1_SCOPE)
gate('S04-herdr1-journal','unknown_herdr1_start',"[entry['kind'] for entry in journal] != ['allocation_intent', 'allocated_shell', 'start_intent', 'ambiguous_start']",'test_herdr1_recover_start_stopped_after_its_start_journal_is_refused')
gate('S04-herdr1-executable','unknown_herdr1_start',"not isinstance(intent.get('native_executable'), str) or not intent.get('native_executable_stat')",'test_herdr1_recover_start_refuses_a_start_that_journaled_no_executable')
gate('S05-herdr1-launch-binding','attest_herdr1_start',"hashlib.sha256(read_bytes(args.launch_file, limit=1024 * 1024)).hexdigest() != binding.get('sha256') or hashlib.sha256(compact(launch).encode()).hexdigest() != binding.get('recipe_sha256')",HERDR1_SCOPE)
gate('S05-herdr1-shell','attest_herdr1_start',"info.get('shell_pid') != shell['pid']",AGY)
gate('S05-herdr1-shell-reused','attest_herdr1_start',"procid.start_identity(shell['pid']) != shell['start_identity']",'test_herdr1_recover_start_refuses_a_reused_shell_pid')
gate('S05-herdr1-moved','attest_herdr1_start',"validate_binding(root, task, attempt, member['pane'], member['terminal_id'], backend=backend)",'test_herdr1_recover_start_refuses_a_moved_pane')
gate('S05-herdr1-displaced','attest_herdr1_start',"validate_binding(root, task, attempt, member['pane'], member['terminal_id'], backend=backend)",'test_herdr1_recover_start_refuses_a_displaced_group')
gate('S05-herdr1-codex','attest_herdr1_start',"not isinstance(installed, dict) or inspect_installed_codex(Path.home()) != installed",'test_herdr1_recover_start_adopts_a_codex_worker_only_from_its_own_installation')
gate('S05-herdr1-argv','attest_herdr1_start',"launch['argv']",AGY,"native_worker_foreground(backend, member)['argv']")
gate('S05-herdr1-predates','attest_herdr1_start',"int(process['start_identity']) <= intent['intent_boot_ticks']",AGY)
gate('S05-herdr1-binary','attest_herdr1_start',"intent['native_executable']",AGY,"os.readlink('/proc/%d/exe' % native_worker_foreground(backend, member)['pid'])")
text_gate('S06-herdr1-recover-route',C+'scripts/tasks_impl.py',"(placement.recover_herdr1_start if herdr1 else placement.recover_hc_start)","placement.recover_hc_start",P+AGY)
text_gate('S06-herdr1-reconcile-route',C+'scripts/tasks_impl.py',"placement.inspect_herdr1_unknown_start if herdr1 else placement.inspect_hc_unknown_start","placement.inspect_hc_unknown_start",P+AGY)
# A start whose command was killed becomes an unknown start only after its lease, and never while its process lives.
KILLED='test_start_killed_right_after_native_creation_is_reconciled_and_recovered'
HELD='test_start_held_by_a_live_process_is_never_promoted'
text_gate('S07-promote',C+'scripts/tasks_impl.py',"        placement.promote_abandoned_start(root, task)\n","",P+KILLED)
gate('S07-promote-lease','promote_abandoned_start',"left > 0",'test_start_inside_its_lease_is_never_promoted')
gate('S07-promote-holder','promote_abandoned_start',"hc_worker_is_live(holder)",HELD)
gate('S07-promote-host','promote_abandoned_start',"holder['host'] != socket.gethostname()",HELD)
gate('S07-promote-journal','promote_abandoned_start',"kinds not in (['start_intent'], ['start_intent', 'ambiguous_start'])",'test_released_start_intent_is_never_promoted')
gate('S07-promote-once','promote_abandoned_start',"kinds == ['start_intent']",'test_start_promotion_stopped_before_its_save_is_finished_by_the_next_run','True')
# A creation receipt that worker-open wrote before it was killed is adopted only for its own start and terminal.
RECEIPTED='test_start_killed_after_its_creation_receipt_was_written_adopts_that_receipt'
OTHER_RECEIPT='test_a_creation_receipt_of_another_start_or_terminal_is_not_adopted'
gate('S08-receipt-adopted','lost_hc_creation',"path.exists()",RECEIPTED)
gate('S08-receipt-scope','lost_hc_creation',"saved == {**answered, 'native_response': answer}",OTHER_RECEIPT,'True')
gate('S08-receipt-terminal','lost_hc_creation',"all(answer.get(key) == value for key, value in response.items())",OTHER_RECEIPT,'True')
gate('S08-readback-terminal','adopt_lost_hc_creation',"member['created_ms'] != item['created_ms']",OTHER_RECEIPT)
gate('S09-task-ahead','promote_abandoned_start',"before is not None",RECEIPTED)
gate('S09-only-the-answer','allocation_before_answer',"all(member.get(key) == value for key, value in entry.items() if key != 'state')",
     'test_a_registry_that_differs_by_more_than_the_answer_is_not_reconciled','True')
gate('S09-proof-ahead','recover_hc_start',"member.get('hc_process_proof')",RECEIPTED)

# Acceptance checks the recorded start for its controller, not the worker's place.
ACCEPT='test_accept_needs_the_recorded_start_but_not_a_located_worker'
text_gate('G44-accept-not-located',C+'scripts/tasks_impl.py',"'verify_started_receipt' if args.state == 'accepted'",
          "'verify_started_attempt' if args.state == 'accepted'",P+ACCEPT)
text_gate('G44-live-states',C+'scripts/tasks_impl.py',"'verify_started_receipt' if args.state == 'accepted'","'verify_started_receipt' if True",P+ACCEPT)
gate('G44-accept-caller','verify_started_receipt',"caller_proof(task['owner'])",ACCEPT,'None')
gate('G44-accept-hc-receipt','verify_started_receipt',"read_hc_started_receipt(root, task, attempt)",ACCEPT,'None')
gate('G44-accept-herdr-receipt','verify_started_receipt',"read_started_receipt(root, task, attempt)",'test_accept_checks_the_recorded_herdr_start_after_its_pane_closed','None')

# group-restore undoes only a displacement that names no location, after every check passes again.
RESTORE='test_group_restore_undoes_only_a_displacement_without_a_location'
for label,expression in [('owner',"group['creator_owner'] != args.owner"),('target',"group['target'] != backend.target"),
                         ('generation',"group['generation'] != args.generation"),('state',"group['state'] != 'displaced'"),
                         ('reconciled',"group.get('reconciliation')"),
                         ('drift',"drift != dict(allocation_id=flagged[0]['allocation_id'], pane=flagged[0].get('pane'), workspace_id=None, tab_id=None)"),
                         ('recheck',"reconcile_group(root, registry, group, backend, backend.inventory()) != 'ready'")]:
    gate('G45-restore-'+label,'restore_group',expression,RESTORE)


gate('G40-derived-route','admit_route',"requested not in {derived['route'], 'agent'}",'test_attempt_refuses_a_route_other_than_the_derived_one_before_reservation',module='tasks_impl.py')
gate('G40-caller','admit_route',"placement.caller_proof(task['owner'])",'test_attempt_refuses_an_unverified_or_foreign_controller_on_every_route',"placement.native([sys.executable, 'caller', 'resolve'])",'tasks_impl.py')
gate('G40-proof-method','derive_route',"proof.get('verified') is not True",'test_route_is_derived_only_from_a_resolved_proof')
gate('G40-agent-start','require_agent_fallback',"any(terminal_start_attempted(attempt) for attempt in prior.get('attempts', []))",'test_agent_fallback_is_refused_after_a_terminal_start_was_attempted',module='tasks_impl.py')
gate('G40-agent-plan','require_agent_fallback',"(plan or {}).get('launch_ready') is not True",'test_agent_fallback_needs_every_condition',module='tasks_impl.py')
gate('G40-agent-pane','require_agent_fallback',"task.get('fresh_worker')",'test_agent_fallback_needs_every_condition',module='tasks_impl.py')
text_gate('G40-hc-machine',C+'scripts/placement.py',"    if crossed:\n","    if False:\n",P+'test_hc_controller_cannot_open_a_saved_herdr1_machine')
# TC18 (c): the saved Codex catalog bound is 4 MiB; back at 1 MiB a real
# models_cache.json (just over 1 MiB) is refused.
text_gate('G46-catalog-limit',C+'scripts/placement.py',"raw = read_bytes(catalog, limit=4 * 1024 * 1024)",
          "raw = read_bytes(catalog, limit=1024 * 1024)",P+'test_codex_quota_plan_catalog_bound_is_four_mib_and_hash_checked')

# The retirement gate that placement-prune and tasks.py retirable share (plan 87a217115737471b, P01-P07).
RETIREMENT_GATE='test_retirement_gate_table'
gate('P01-state','retirement_gate',"task['state'] not in {'reviewing', 'needs-user', 'accepted', 'cancelled'}",RETIREMENT_GATE)
gate('P02-envelope','retirement_gate',"not task.get('envelope_receipt')",RETIREMENT_GATE)
gate('P03-model','retirement_gate',"not model_matches(attempt.get('requested_model'), attempt.get('observed_model'))",RETIREMENT_GATE)
gate('P04-effort','retirement_gate',"attempt.get('observed_effort') != attempt.get('effort')",RETIREMENT_GATE)
gate('P05-settled','retirement_gate',"not task.get('worker_settled')",RETIREMENT_GATE)
gate('P06-uuid','retirement_gate',"not re.fullmatch('[0-9a-f-]{36}', attempt.get('native_session') or attempt.get('observed_session') or '')",RETIREMENT_GATE)
gate('P07-placement','retirement_gate',"not member or member['target']['route'] != 'hc' or member['role'] == 'anchor'",RETIREMENT_GATE)
# P07 must also fail T9: a record whose placement says anchor is never a retire class.
GATES.append(dict(GATES[-1],id='P07-placement-T9',test='test_retirable.RetirableClassTest.test_t09_anchor_is_never_listed_for_retirement'))

# hc-route.md "Where a worker is placed": readable names, the document readback after
# worker-open and the creator-only visibility report.
NAMES='test_worker_place_names.PlaceNamesTest.'
for identifier,function,expression,test,replacement in [
        ('G43-space-name','new_group',"worker_space_name(backend.controller_title(), backend.controller)",
         'test_new_group_space_and_tab_names_for_build_review_plan_and_helper','None'),
        ('G43-tab-name','open_allocation',"worker_tab_name(task, record if helper else None)",
         'test_new_group_space_and_tab_names_for_build_review_plan_and_helper',"member['label']"),
        ('G43-task-label','Hc.labels',"member['role'] != 'anchor' and member.get('task_id')",
         'test_new_group_space_and_tab_names_for_build_review_plan_and_helper','False'),
        ('G43-readback','open_allocation',"require_visible(readback['document'], group, member)",
         'test_worker_open_fails_closed_when_the_document_lacks_the_tab','None'),
        ('G43-report-creator','visibility_report',"group.get('creator_owner') != args.owner or group.get('target') != backend.target",
         'test_report_lists_present_and_missing_for_the_creator_only_and_writes_nothing','False'),
        ('G43-republish-absent','republish_group',"not all(seen.values())",
         'test_group_reconcile_restores_a_removed_space_with_versioned_write_and_readback','False'),
        # The review notes of PR 1450.
        ('N1-layout-drift','reconcile_group',"group['state'] == 'displaced' and was_ready and isinstance(backend, Hc)",
         'test_group_displaced_only_by_its_absent_layout_is_republished_by_group_reconcile','False'),
        ('N1-layout-route','reconcile_container',"layout_displaced(group)",
         'test_group_displaced_only_by_its_absent_layout_is_republished_by_group_reconcile','False'),
        ('N2-refill','Hc.intent',"t['id'] == member['tab_id'] and empty_tab(t)",
         'test_group_reconcile_refills_an_own_tab_that_lost_its_pane','False'),
        ('N2-hint','reconcile_group',"empty_tab(tab) and tab['id'] in own_tabs",
         'test_group_reconcile_refills_an_own_tab_that_lost_its_pane','False'),
        ('N5-number','worker_tab_name',"number > 1",
         'test_second_and_later_helper_tabs_of_one_task_carry_their_number','False')]:
    GATES.append(dict(id=identifier,function=function,expression=expression,replacement=replacement,
                      module='placement.py',test=NAMES+test))
# A text gate: the AST splice counts columns in characters, and this line holds a non-ASCII '·'.
text_gate('N4-cap','placement.py',"short_title(display_text(title), SPACE_TITLE_LIMIT)","display_text(title)",
          NAMES+'test_space_name_caps_the_controller_title_at_40_characters')

# Reserved hc placement handoff (2026-12-19 ee04ef27): allow unstarted reserved hc placements,
# keep receipt/group-member checks and start-intent/unknown-start refusals enforced.
HANDOFF_RESERVED='test_handoff_succeeds_for_reserved_unstarted_hc_placement_in_ambiguous_group'
HANDOFF_RECEIPT='test_handoff_refuses_foreign_altered_or_mismatched_creation_receipt'
HANDOFF_MAYBE='test_handoff_refuses_placement_whose_creation_may_have_happened'
# A member left 'creating' before its start intent (2026-12-19): released at the source, or settled
# only when nothing shows that a creation may have happened.
STUCK_REFUSES='test_stuck_member_settle_refuses_any_possible_creation'
BEFORE_RUN='test_hc_lease_expiry_before_native_run_releases_the_member'
text_gate('U01-release','placement.py',"        release()\n        raise\n    try:","        raise\n    try:",
          'test_worker_placement.PlacementTest.test_hc_lease_expiry_before_start_intent_leaves_no_blocking_member')
gate('U01-void-intent','open_allocation.release',"hc_token",BEFORE_RUN)
RELEASE="isinstance(error, NativeRejected) and error.pre_dispatch and 'creation_receipt' not in member"
gate('U03-pre-dispatch-release','open_allocation',RELEASE,
     'test_hc_lease_expiry_at_the_last_check_before_hc_run_releases_the_member')
gate('U03-acknowledged-rejection','open_allocation',"error.pre_dispatch",'test_hc_run_rejection_after_dispatch_stays_an_unknown_start','True')
DOUBT='test_stuck_member_with_an_unsaved_start_intent_refuses_any_doubt'
gate('U04-checkpoint','unsaved_start_intent_only',"index['heads'].index(head) >= entries.index(intent)",DOUBT)
gate('U04-intent-hash','unsaved_start_intent_only',"hashlib.sha256(read_bytes(path)).hexdigest() == intent.get('intent_receipt_sha256')",DOUBT,'True')
gate('U04-single-intent','unsaved_start_intent_only',"len(started) != 1",DOUBT)
UNCOVERED='test_interrupted_release_settlement_refuses_an_intent_the_release_does_not_cover'
gate('U05-released-file','unsaved_start_intent_only',"hashlib.sha256(read_bytes(path)).hexdigest() in released",UNCOVERED,'True')
gate('U05-released-record','settle_creating_member',"all(sha in released for sha in recorded)",UNCOVERED,'True')
gate('U05-native-state','settle_creating_member',"native_start.get('state') != 'intent'",UNCOVERED)
gate('U05-native-receipt','settle_creating_member',"native_start.get('intent_receipt_sha256') not in released",UNCOVERED)
for label,expression in [('generation',"group['generation'] != args.generation"),
                         ('files',"any(item.exists() or item.is_symlink() for item in files)"),
                         ('publication',"any(record.get('publication_state') not in (None, 'not-started') for record in (member, saved))"),
                         ('native-start',"native_start is not None and (native_start.get('state') != 'intent' or native_start.get('intent_receipt_sha256') not in released)"),
                         ('start-unknown',"started.get('start_unknown')"),
                         ('lineage',"not unsaved_start_intent_only(root, task, attempt, member, index)"),
                         ('evidence',"not evidence.is_absolute() or not evidence.is_relative_to(Path(root))")]:
    gate('U02-'+label,'settle_creating_member',expression,STUCK_REFUSES)
READBACK="    if found:\n        raise ValueError('native readback shows this allocation"
text_gate('U02-readback',C+'scripts/placement.py',READBACK,READBACK.replace('if found:','if False:'),P+STUCK_REFUSES)
# A herdr1 worker and a helper are renewed, released and settled like an auto-v1 hc worker (BUG-2, BUG-4).
RENEWS='test_herdr1_reserved_allocation_renews_quota_and_pre_dispatch_failure_releases_creating'
HELPER_RELEASE='test_pre_dispatch_refusal_releases_a_helper_on_both_routes'
ABANDONED_CLEARS='test_group_settle_allocation_clears_abandoned_herdr1_and_helper_creating_member'
ABANDONED_REFUSES='test_group_settle_refuses_a_herdr1_or_helper_creation_that_may_have_happened'
gate('V01-renew-herdr1','unstarted_hc_reservation',"target.get('route') not in {'hc', 'herdr1'}",RENEWS,"target.get('route') != 'hc'")
gate('V01-reserved-herdr1','unstarted_reserved_placement',"target.get('route') not in {'hc', 'herdr1'}",RENEWS,"target.get('route') != 'hc'")
gate('V02-herdr1-pre-dispatch','Herdr.create_member',"NativeRejected(str(error),pre_dispatch=True)",RENEWS,'ValueError(str(error))')
gate('V02-herdr1-release','open_allocation',RELEASE,RENEWS,'hc_token and '+RELEASE)
gate('V02-helper-release','open_allocation',RELEASE,HELPER_RELEASE,'not helper and '+RELEASE)
gate('V03-helper-record','settle_creating_member',"[a] if worker else a.get('helpers', [])",ABANDONED_CLEARS,'[a]')
gate('V03-allocation-record','settle_creating_member',"(record.get('placement') or {}).get('allocation_id') == member['allocation_id']",ABANDONED_REFUSES,'True')
gate('V03-legacy-hc','settle_creating_member',"hc_worker or (worker and task.get('quota_policy') == 'auto-v1')",
     'test_group_settle_refuses_a_legacy_hc_worker',"worker and task.get('quota_policy') == 'auto-v1'")
gate('V04-quiet','settle_creating_member',"not hc_worker and isinstance(creating_at, (int, float)) and clock() - creating_at < SETTLE_QUIET_SECONDS",ABANDONED_REFUSES)
gate('V04-record-fields','settle_creating_member',"any(holder.get(field) for field in _RESERVED_ABSENT_RECORD_FIELDS)",ABANDONED_REFUSES)
gate('V05-helper-start-fields','settle_creating_member',"attempt if worker else {}",ABANDONED_REFUSES,'attempt')
text_gate('V05-helper-void',C+'scripts/placement.py',"    if worker:\n        void_start_intent(","    if True:\n        void_start_intent(",P+ABANDONED_REFUSES)
gate('V05-helper-lineage','unsaved_start_intent_only',"member['role'] == 'worker'",ABANDONED_REFUSES,'True')
gate('V06-tab-label','allocation_objects',"tab.get('label') == member['label']",ABANDONED_REFUSES)
gate('V06-unreceipted-tab','allocation_objects',"wid == group['workspace_id'] and tab['tab_id'] not in receipted",ABANDONED_REFUSES)
gate('V06-agent-name','allocation_objects',"item.get('name') == member['agent_name']",ABANDONED_REFUSES)

gate('H01-reserved-allowed','transfer_supervision',"unstarted_reserved_placement(root, task, attempt, registry=registry)",HANDOFF_RESERVED,'False')
gate('H02-receipt-validate','transfer_supervision',"validate_record(root, receipt_adapter(member['target']), member)",HANDOFF_RECEIPT,'None')
gate('H02-group-target','transfer_supervision',"group['key'] != group_key(group['creator_owner'], group['target']) or member['target'] != group['target']",HANDOFF_RECEIPT,'False')
gate('H02-member-unique','transfer_supervision',"len(found) != 1",HANDOFF_RECEIPT,'not found')
gate('H02-member-fields','transfer_supervision',"any(found[0].get(k) != member.get(k) for k in ('creator_owner', 'target', 'pane', 'terminal_id', 'creation_receipt', 'creation_sha256', 'native_receipt', 'native_sha256'))",HANDOFF_RECEIPT,'False')
text_gate('H02-member-missing',C+'scripts/placement.py',"            if len(found) != 1 or any(found[0].get(k) != member.get(k) for k in","            if not found: continue\n            if len(found) != 1 or any(found[0].get(k) != member.get(k) for k in",P+HANDOFF_RECEIPT)
gate('H03-worker-only','transfer_supervision',"record is attempt",HANDOFF_MAYBE,'True')
gate('H03-bypass-unstarted','transfer_supervision',"unstarted_reserved_placement(root, task, attempt, registry=registry)",HANDOFF_MAYBE,'True')
gate('H03-state-reserved','unstarted_reserved_placement',"member.get('state') != 'reserved'",HANDOFF_MAYBE,'False')
gate('H03-generation-none','unstarted_reserved_placement',"member.get('generation') is not None",HANDOFF_MAYBE,'False')
gate('H03-member-fields','unstarted_reserved_placement',"any(member.get(field) is not None for field in _RESERVED_ABSENT_MEMBER_FIELDS)",HANDOFF_MAYBE,'False')
gate('H03-native-start','unstarted_reserved_placement',"attempt.get('native_start') is not None",HANDOFF_MAYBE,'False')
gate('H03-native-started','unstarted_reserved_placement',"attempt.get('native_started')",HANDOFF_MAYBE,'False')
gate('H03-start-unknown','unstarted_reserved_placement',"attempt.get('start_unknown')",HANDOFF_MAYBE,'False')
gate('H03-record-fields','unstarted_reserved_placement',"any(attempt.get(field) for field in _RESERVED_ABSENT_RECORD_FIELDS)",HANDOFF_MAYBE,'False')
gate('H03-disk-artifacts','unstarted_reserved_placement',"candidate.exists() or candidate.is_symlink()",HANDOFF_MAYBE,'False')
gate('H03-group-consistency','unstarted_reserved_placement',"group is not None and (group.get('key') != member['group_key'] or group.get('creator_owner') != member['creator_owner'] or group.get('target') != target)",HANDOFF_MAYBE,'False')
gate('H03-registry-member','unstarted_reserved_placement',"any(item.get('allocation_id') == member['allocation_id'] for item in generation.get('members', []))",HANDOFF_MAYBE,'False')
gate('H03-lineage-started','unstarted_reserved_placement',"any(entry.get('task_id') == task['id'] and entry.get('attempt') == attempt['number'] and entry.get('kind') in _LINEAGE_STARTED_KINDS for entry in entries)",HANDOFF_MAYBE,'False')
gate('H03-lineage-allocation','unstarted_reserved_placement',"len(relevant) == 1 and relevant[0].get('kind') == 'allocation_intent' and relevant[0].get('task_id') == task['id'] and relevant[0].get('attempt') == attempt['number'] and relevant[0].get('nonce') == attempt.get('nonce')",HANDOFF_MAYBE,'True')


def mutate(source,row):
    if row['function']=='text':
        if source.count(row['old'])!=1:raise ValueError(row['id']+': expected one production text match')
        return source.replace(row['old'],row['replacement'],1)
    tree=ast.parse(source)
    pieces=row['function'].split('.')
    scope=tree
    for piece in pieces:
        matches=[n for n in scope.body if isinstance(n,(ast.FunctionDef,ast.ClassDef)) and n.name==piece]
        if len(matches)!=1:raise ValueError('function match is not unique: '+row['function'])
        scope=matches[0]
    try: target=ast.parse(row['expression'],mode='eval').body
    except SyntaxError:target=ast.parse(row['expression']).body[0]
    target_dump=ast.dump(target,include_attributes=False)
    matches=[n for n in ast.walk(scope) if type(n) is type(target)   # a cheap first test: dumping every node is slow
             and ast.dump(n,include_attributes=False)==target_dump]
    if len(matches)!=1:raise ValueError(f"{row['id']}: expected one guard, found {len(matches)}")
    match=matches[0];lines=source.splitlines(keepends=True)
    start=sum(len(line) for line in lines[:match.lineno-1])+match.col_offset
    end=sum(len(line) for line in lines[:match.end_lineno-1])+match.end_col_offset
    result=source[:start]+row['replacement']+source[end:]
    ast.parse(result)
    return result


def _link_or_copy(src, dst):
    try:
        os.link(src, dst)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        shutil.copy2(src, dst)


def setup_root(runner):
    """The setup checkout that holds this runner. Anywhere else, one line on stderr and exit 2.

    The runners copy files of that checkout. In another layout the same levels up are a directory outside the
    checkout, such as the parent of a home directory, so each runner calls this before it copies or writes."""
    scripts=Path(runner).resolve().parent
    root=Path(os.path.normpath(scripts/'../../../../../..'))
    if scripts!=root/C/'scripts' or not (root/'cookbooks/claude-code/chief-of-staff-skill.rb').is_file():
        print(f'{Path(runner).name}: run this from a setup checkout that holds the skill at {C}; nothing was copied',
              file=sys.stderr)
        raise SystemExit(2)
    return root


def shard(text):
    """The slice of shard K of N for "K/N": it deals the rows to the N shards one at a time."""
    index, count = (int(part) for part in text.split('/'))
    if not 1 <= index <= count:
        raise ValueError(text)
    return slice(index - 1, None, count)


# Mutants that an older Python cannot kill, with the version each needs. The test of G19-brief runs a hook suite of the
# setup repository. Its listener expects TimeoutError from a socket timeout, which Python raises since 3.10. Before
# that the listener stops, and the suite passes whatever the brief sends.
NEEDS_PYTHON={'G19-brief':(3,10)}


def left_out(rows,version=sys.version_info):
    """The names of the rows that need a later Python than version."""
    return [r['id'] for r in rows if tuple(version[:2])<NEEDS_PYTHON.get(r['id'],(0,))]


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--output',required=True,type=Path)
    cli.add_argument('--gate',action='append',help='Run selected gate prefixes during diagnosis.')
    cli.add_argument('--jobs',type=int,default=min(8,os.cpu_count() or 1))
    cli.add_argument('--shard',type=shard,default='1/1',help='Run part K of N of the selected gates, as K/N.')
    args=cli.parse_args();repo=setup_root(__file__)
    args.output.mkdir(parents=True,exist_ok=False,mode=0o700)
    if args.jobs < 1:
        raise ValueError('--jobs must be positive')
    rows=[r for r in GATES if not args.gate or any(r['id'].startswith(g) for g in args.gate)][args.shard]
    skipped=left_out(rows)
    if skipped:print('left out, they need a later Python:',*skipped,flush=True)
    rows=[r for r in rows if r['id'] not in skipped]
    if not rows:raise ValueError('no selected gates')
    template=args.output/'_template'
    # bin/test-claude-distribution (G23) also reads the vendored pstack cookbook (#1392).
    for cookbook in ['claude-code','codex-cli','herdr','pstack']:
        shutil.copytree(repo/'cookbooks'/cookbook,template/'cookbooks'/cookbook,ignore=shutil.ignore_patterns('__pycache__'))
    pin_dir=repo/'cookbooks/lxc-es-memory/files';(template/pin_dir.relative_to(repo)).mkdir(parents=True)
    for pin in sorted(pin_dir.glob('*.pin')):shutil.copy2(pin,template/pin.relative_to(repo))
    (template/'bin').mkdir()
    shutil.copy2(repo/'bin/test-claude-distribution',template/'bin/test-claude-distribution')
    def run(name,tests,row=None):
        directory=args.output/name
        copied=directory/'repo'
        shutil.copytree(template,copied,copy_function=_link_or_copy)
        scripts=copied/'cookbooks/claude-code/files/skills/chief-of-staff/scripts'
        if row:
            file=(copied/row['module']) if '/' in row['module'] else scripts/row['module']
            source=file.read_text();changed=mutate(source,row);file.unlink();file.write_text(changed)
            (directory/'mutation.diff').write_text(''.join(difflib.unified_diff(source.splitlines(True),changed.splitlines(True),fromfile=row['module'],tofile=row['id'])))
        env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',COS_STATE_DIR=str(directory/'state'))
        result=subprocess.run([sys.executable,'-m','unittest','-v',*tests],cwd=scripts,env=env,
                              capture_output=True,text=True,timeout=900 if row is None else 180)
        output=result.stdout+result.stderr;(directory/'output.txt').write_text(output)
        return result.returncode,output
    code,output=run('baseline',sorted({r['test'] for r in rows}))
    if code:raise RuntimeError('behavioral baseline failed; see baseline/output.txt')
    def run_row(row):
        try:
            code,output=run(row['id'],[row['test']],row)
            killed=(code!=0 and 'FAILED (failures=' in output and '\nERROR:' not in output
                    and not any(message in output for message in ('ImportError:','SyntaxError:',
                        'ModuleNotFoundError:','FileNotFoundError:','TimeoutExpired:'))
                    and re.search(r'^FAIL: '+re.escape(row['test'].rsplit('.',1)[1])+r'\b',output,re.M) is not None)
            result=dict(gate=row['id'],function=row['function'],test=row['test'],matched=1,
                        exit_code=code,killed=killed,log=str(args.output/row['id']/'output.txt'))
        except (ValueError,subprocess.TimeoutExpired) as error:
            result=dict(gate=row['id'],killed=False,invalid=str(error))
        return result
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results=list(pool.map(run_row,rows))
    (args.output/'summary.json').write_text(json.dumps(results,indent=2)+'\n')
    for result in results:
        print(result['gate'],'KILLED' if result['killed'] else 'SURVIVED/INVALID',flush=True)
    return 0 if all(r['killed'] for r in results) else 1


if __name__=='__main__':sys.exit(main())
