"""Conservative quota classifiers; records are evidence, never tool instructions."""

import json
import argparse
import ctypes
import hashlib
from datetime import datetime, timezone
import re
import math
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import tempfile
import time
import uuid

import agy
import procid


def unknown(reason):
    return {'status': 'unknown', 'reason': reason, 'reset': None}


def claude_quota(record, now):
    if not isinstance(record, dict):
        return unknown('invalid_record')
    if (record.get('type') != 'assistant' or record.get('isApiErrorMessage') is not True
            or record.get('error') != 'rate_limit' or record.get('apiErrorStatus') != 429):
        return unknown('not_interactive_quota')
    quota = record.get('quotaLimits')
    if not isinstance(quota, dict) or quota.get('status') != 'rejected':
        return unknown('missing_rejection')
    scope = quota.get('rateLimitType')
    if scope not in {'five_hour', 'seven_day'}:
        return {'status': 'adapter_block', 'reason': 'unsupported_claude_scope', 'reset': None}
    overage = quota.get('isUsingOverage')
    if overage is not False:
        return {'status': 'adapter_block', 'reason': 'unsupported_overage_state', 'reset': None}
    reset = quota.get('resetsAt')
    if type(reset) is not int or reset <= now:
        return unknown('missing_or_expired_reset')
    params = record.get('apiErrorParams')
    if params is not None and not isinstance(params, dict):
        return {'status': 'adapter_block', 'reason': 'invalid_api_error_params', 'reset': None}
    other = (params or {}).get('rate_limit_info')
    if other is not None:
        if not isinstance(other, dict):
            return {'status': 'adapter_block', 'reason': 'contradictory_rate_limit_info', 'reset': None}
        for field in ('status', 'resetsAt', 'rateLimitType', 'isUsingOverage'):
            if field in other and other[field] != quota.get(field):
                return {'status': 'adapter_block', 'reason': 'contradictory_rate_limit_info', 'reset': None}
    return {'status': 'exhausted', 'reason': scope, 'reset': reset}


def codex_rpc(result, now):
    if not isinstance(result, dict):
        return unknown('invalid_rpc_result')
    rate = result.get('rateLimits')
    if not isinstance(rate, dict) or not isinstance(rate.get('limitId'), str) or not rate['limitId']:
        return unknown('missing_scope')
    windows = [rate.get('primary'), rate.get('secondary')]
    present = [window for window in windows if window is not None]
    if not present:
        return unknown('missing_windows')
    reached = []
    for window in present:
        if not isinstance(window, dict):
            return unknown('invalid_window')
        used, reset = window.get('usedPercent'), window.get('resetsAt')
        if type(used) not in (int, float) or not math.isfinite(used) or used < 0 or type(reset) is not int:
            return unknown('invalid_window')
        if reset <= now:
            return unknown('expired_reset')
        if used >= 100:
            reached.append(reset)
    allowed = result.get('ordinaryUsageAllowed')
    spend = rate.get('spendControlReached')
    if reached:
        if allowed is True:
            return unknown('contradictory_allowance')
        return {'status': 'exhausted', 'reason': 'ordinary_window_reached', 'reset': min(reached)}
    if allowed is True and spend is False:
        return {'status': 'available', 'reason': 'ordinary_usage_allowed', 'reset': None}
    return unknown('unconfirmed_allowance')


def codex_rollout(record, now):
    if not isinstance(record, dict) or record.get('type') != 'event_msg':
        return unknown('not_token_count')
    payload = record.get('payload')
    if not isinstance(payload, dict) or payload.get('type') != 'token_count':
        return unknown('not_token_count')
    limits = payload.get('rate_limits')
    if not isinstance(limits, dict) or not limits.get('limit_id'):
        return unknown('missing_scope')
    reached = []
    for window in (limits.get('primary'), limits.get('secondary')):
        if window is None:
            continue
        if not isinstance(window, dict):
            return unknown('invalid_window')
        used, reset = window.get('used_percent'), window.get('resets_at')
        if type(used) not in (int, float) or not math.isfinite(used) or used < 0 or type(reset) is not int:
            return unknown('invalid_window')
        if reset <= now:
            return unknown('expired_reset')
        if used >= 100:
            reached.append(reset)
    if reached:
        return {'status': 'exhausted', 'reason': 'ordinary_window_reached', 'reset': min(reached)}
    return unknown('rollout_does_not_prove_available')


def candidate_order(preferred, *, review_author=None):
    """Return the owner's fixed preference order before feasibility filtering."""
    orders = {'agy': ('agy', 'codex', 'claude'), 'either': ('agy', 'codex', 'claude'),
              'codex': ('codex', 'agy', 'claude'), 'claude': ('claude', 'agy', 'codex')}
    if preferred == 'review':
        if review_author not in {'codex', 'claude', 'agy'}:
            raise ValueError('review requires a known author harness')
        return [item for item in orders['agy'] if item != review_author]
    if preferred not in orders or review_author is not None:
        raise ValueError('unknown or inconsistent preferred harness')
    return list(orders[preferred])


def agy_cell(work_type, *, stage=None, failed_check=False):
    """Return the owner-selected agy cell without changing another harness.

    A tuple of models is an ordered list of alternatives: the cell names the first one
    until resolve_agy_cell binds it to the first one a saved catalog lists.
    """
    xhigh = ('gemini-4-neon-xhigh', 'gemini-4-neon-high', 'gemini-4-hydrogen-high')
    high = ('gemini-4-neon-high', 'gemini-4-hydrogen-high')
    cells = {
        'Implementation, well specified': 'gemini-4-hydrogen-medium',
        'Implementation, exacting': xhigh,
        'Small edits, extraction': 'gemini-4-hydrogen-medium',
        'Review, security': high,
        'Documents, PRDs': high,
        'Operations, infrastructure changes': 'gemini-4-hydrogen-high',
        'Daily admin (mail, calendar)': 'gemini-4-hydrogen-medium',
        'Checkable output (tests, verifier)': 'gemini-4-hydrogen-low',
    }
    stages = {
        'Implementation, ambiguous, multi-file or migration': {'plan': xhigh, 'build': 'gemini-4-hydrogen-medium',
                                                                'failed-check fix': 'gemini-4-hydrogen-high'},
        'Research, many sources': {'readers': 'gemini-4-hydrogen-medium', 'synthesis': high},
    }
    if work_type in stages:
        if stage not in stages[work_type]:
            raise ValueError('agy stage is required and must match the work type')
        model = stages[work_type][stage]
    elif work_type in cells and stage is None:
        model = cells[work_type]
    else:
        raise ValueError('agy is unavailable for this work type or stage')
    if type(failed_check) is not bool:
        raise ValueError('failed-check flag must be boolean')
    if failed_check:
        model = 'gemini-4-hydrogen-high'
    if not isinstance(model, tuple):
        return {'model': model, 'effort': agy.VARIANTS[model], 'profile_isolated': False}
    alternatives = [{'model': item, 'effort': agy.VARIANTS[item]} for item in model]
    return {'model': alternatives[0]['model'], 'effort': alternatives[0]['effort'], 'profile_isolated': False,
            'alternatives': alternatives}


def resolve_agy_cell(cell, available):
    """Bind an agy cell to its first row alternative in `available`, a set of (model, effort) pairs.

    Row order decides; the catalog's own order never does. A cell without alternatives is its
    own only alternative.
    """
    choices = cell.get('alternatives', [{'model': cell['model'], 'effort': cell['effort']}])
    for index, choice in enumerate(choices):
        if (choice['model'], choice['effort']) in available:
            return {**cell, 'model': choice['model'], 'effort': choice['effort'], 'alternative_index': index}
    raise ValueError('agy catalog lists none of the row alternatives: '
                     + ', '.join(choice['model'] + '/' + choice['effort'] for choice in choices))


def work_row(work_type, *, stage=None, review_author=None, failed_check=False, long_work=False, base_models=None):
    """Return the fixed dispatch cells; this does not establish eligibility or quota."""
    if (not isinstance(work_type, str) or (stage is not None and not isinstance(stage, str))
            or (review_author is not None and not isinstance(review_author, str))
            or type(failed_check) is not bool or type(long_work) is not bool):
        raise ValueError('work classification flags must be boolean')
    rows = {
        'Implementation, well specified': ('agy', ('sonnet', 'medium'), ('gpt-6.1-sol', 'high')),
        'Implementation, exacting': ('agy', ('opus', 'xhigh' if long_work else 'high'), ('gpt-6.1-sol', 'max')),
        'Small edits, extraction': ('either', ('haiku', 'medium'), ('gpt-6-luna', 'low')),
        'Review, security': ('review', ('opus', 'high'), ('gpt-6.1-sol', 'high')),
        'Documents, PRDs': ('agy', ('opus', 'high'), None),
        'Operations, infrastructure changes': ('either', ('opus', 'high'), ('gpt-6.1-sol', 'high')),
        'Daily admin (mail, calendar)': ('agy', ('haiku', 'medium'), None),
    }
    if work_type == 'Implementation, ambiguous, multi-file or migration':
        choices = {'plan': ('gpt-6.1-sol', 'xhigh'), 'build': ('gpt-6.1-terra', 'medium'),
                   'failed-check fix': ('gpt-6.1-terra', 'high')}
        if stage not in choices:
            raise ValueError('ambiguous implementation requires a supported stage')
        row = ('agy', ('opus', 'xhigh' if long_work else 'high'), choices[stage])
    elif work_type == 'Research, many sources':
        if stage not in {'readers', 'synthesis'}:
            raise ValueError('research requires a supported stage')
        row = ('agy', ('haiku', 'medium') if stage == 'readers' else ('opus', 'high'), None)
    elif work_type == 'Checkable output (tests, verifier)':
        if stage is not None or not isinstance(base_models, dict) or set(base_models) != {'claude', 'codex'} \
                or any(not isinstance(value, str) or not value.strip() for value in base_models.values()):
            raise ValueError('checkable output requires both original row models')
        effort = 'high' if failed_check else 'low'
        row = ('either', (base_models['claude'], effort), (base_models['codex'], effort))
    elif work_type in rows and stage is None:
        row = rows[work_type]
    else:
        raise ValueError('unsupported worker row or stage')
    preferred, claude, codex = row
    order = candidate_order(preferred, review_author=review_author)
    agy_stage = stage if work_type in {'Implementation, ambiguous, multi-file or migration',
                                       'Research, many sources'} else None
    agy_model = agy_cell(work_type, stage=agy_stage, failed_check=failed_check)
    cells = {'claude': {'model': claude[0], 'effort': claude[1]},
             'codex': {'model': codex[0], 'effort': codex[1]} if codex else None,
             'agy': agy_model}
    return {'work_type': work_type, 'default': preferred, 'stage': stage, 'order': order, 'cells': cells,
            'codex_quota_fallback': ({'model': 'gpt-6.1-sol', 'effort': 'high',
                                      'source_row': 'Operations, infrastructure changes'} if codex is None else None)}


def selection_request(document, task, task_dir, owner_epoch):
    """Validate a controller proposal; returned eligibility is not launch authority."""
    fields = {'schema', 'task_id', 'owner_epoch', 'origin_receipt_sha256', 'work_type', 'stage',
              'review_author', 'failed_check', 'long_work', 'base_models', 'profile', 'route',
              'allowed_harnesses', 'required_tools', 'plans'}
    if (not isinstance(document, dict) or set(document) != fields
            or document.get('schema') != 'quota-selection-request-v1'
            or document.get('task_id') != task.get('id') or document.get('owner_epoch') != owner_epoch
            or document.get('origin_receipt_sha256') != (task.get('origin') or {}).get('receipt_sha256')
            or not re.fullmatch(r'[a-f0-9]{64}', str(document.get('origin_receipt_sha256') or ''))):
        raise ValueError('selection proposal scope or schema differs from the task')
    profile, route = document['profile'], document['route']
    if (not isinstance(profile, str) or profile not in {'common', 'dev', 'cos', 'writing'}
            or not isinstance(route, str) or route not in {'hc', 'herdr1'}):
        raise ValueError('selection proposal needs a supported local route and profile')
    allowed, tools, plans = document['allowed_harnesses'], document['required_tools'], document['plans']
    if (not isinstance(allowed, list) or not allowed
            or any(not isinstance(item, str) or item not in {'claude', 'codex', 'agy'} for item in allowed)
            or len(set(allowed)) != len(allowed) or not isinstance(tools, list)
            or any(not isinstance(item, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', item) for item in tools)
            or len(set(tools)) != len(tools)
            or not isinstance(plans, dict) or any(key not in {'claude', 'codex', 'agy'} for key in plans)):
        raise ValueError('selection proposal has invalid boundaries, tools or plans')
    row = work_row(document['work_type'], stage=document['stage'], review_author=document['review_author'],
                   failed_check=document['failed_check'], long_work=document['long_work'],
                   base_models=document['base_models'])
    mode = task.get('workspace_mode')
    if not isinstance(mode, str) or mode not in {'repository_read', 'repository_write', 'no_repository'}:
        raise ValueError('selection workspace mode is unavailable')
    eligible, excluded = [], []
    for name in row['order']:
        reason = ('owner_data_boundary' if name not in allowed else
                  'repository_not_declared' if name == 'codex' and mode == 'no_repository' else None)
        if reason:
            excluded.append({'candidate': name, 'reason': reason})
            continue
        reference = plans.get(name)
        if (not isinstance(reference, dict) or set(reference) != {'path', 'sha256'}
                or not isinstance(reference.get('path'), str)
                or not Path(reference['path']).is_absolute()
                or '..' in Path(reference['path']).parts
                or not Path(reference['path']).is_relative_to(Path(task_dir))
                or not re.fullmatch(r'[a-f0-9]{64}', str(reference.get('sha256') or ''))):
            raise ValueError('eligible candidate lacks a task-contained prepared plan')
        eligible.append(name)
    if not eligible:
        raise ValueError('selection proposal has no eligible candidate')
    return {'authority': 'proposal_only', 'row': row, 'candidates': eligible, 'excluded': excluded,
            'required_tools': list(tools), 'profile': profile, 'route': route}


def select(candidates, signals, now):
    """Choose only by structured status; callers must enforce policy and lineage."""
    skipped = []
    for candidate in candidates:
        signal = signals.get(candidate) or unknown('not_probed')
        status = signal.get('status')
        if status not in {'available', 'exhausted', 'unknown'}:
            return {'status': 'technical_block', 'selected': None, 'reason': signal.get('reason')}
        if status == 'exhausted' and type(signal.get('reset')) is int and signal['reset'] > now:
            skipped.append(candidate)
            continue
        basis = 'positive' if status == 'available' else 'preferred_unknown'
        return {'status': 'selected', 'selected': candidate, 'launch_basis': basis, 'skipped': skipped}
    return {'status': 'needs_owner', 'selected': None, 'skipped': skipped}


def eligible_candidates(candidates, eligibility):
    """Keep known infeasibility distinct from runtime security failures."""
    if (not isinstance(candidates, list) or not candidates or len(set(candidates)) != len(candidates)
            or any(item not in {'codex', 'claude', 'agy'} for item in candidates)
            or not isinstance(eligibility, dict) or set(eligibility) != set(candidates)):
        raise ValueError('invalid eligibility proposal')
    feasible, skipped = [], []
    for harness in candidates:
        item = eligibility[harness]
        if not isinstance(item, dict) or item.get('status') not in {'eligible', 'infeasible', 'technical_block'}:
            raise ValueError('invalid candidate eligibility')
        status, reason = item['status'], item.get('reason')
        if status != 'eligible' and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError('candidate exclusion needs an explicit reason')
        if status == 'technical_block':
            return {'status': 'technical_block', 'candidate': harness, 'reason': reason}
        if status == 'eligible':
            feasible.append(harness)
        else:
            skipped.append({'candidate': harness, 'reason': reason})
    return {'status': 'eligible' if feasible else 'no_eligible_candidates', 'candidates': feasible, 'skipped': skipped}


def selection_proposal(context, candidates, signals, now):
    """Build a short-lived proposal; callers must still prove every input."""
    if (not isinstance(context, dict) or not isinstance(candidates, list) or not candidates
            or len(set(candidates)) != len(candidates) or any(item not in {'codex', 'claude', 'agy'} for item in candidates)
            or not isinstance(signals, dict) or type(now) is not int):
        raise ValueError('invalid selection proposal context')
    fresh = {}
    bounds = {}
    for name in candidates:
        signal = signals.get(name, unknown('not_probed'))
        if not isinstance(signal, dict):
            raise ValueError('invalid proposed quota signal')
        signal = dict(signal)
        if signal.get('status') == 'available':
            observed, valid = signal.get('observed_at'), signal.get('valid_until')
            if (type(observed) is not int or type(valid) is not int or observed > now
                    or now >= min(observed + 60, valid)):
                signal = unknown('positive_quota_expired_or_unbound')
            else:
                bounds[name] = min(observed + 60, valid)
        if signal.get('status') == 'exhausted' and type(signal.get('reset')) is int and signal['reset'] > now:
            bounds[name] = signal['reset']
        fresh[name] = signal
    outcome = select(candidates, fresh, now)
    considered = candidates[:candidates.index(outcome['selected']) + 1] if outcome.get('selected') else candidates
    expiry = min([now + 60] + [bounds[name] for name in considered if name in bounds])
    context_bytes = json.dumps(context, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    signal_bytes = json.dumps({name: fresh[name] for name in considered}, sort_keys=True,
                              separators=(',', ':'), ensure_ascii=False).encode()
    return {'authority': 'proposal_only', 'context_sha256': hashlib.sha256(context_bytes).hexdigest(),
            'signals_sha256': hashlib.sha256(signal_bytes).hexdigest(), 'candidates': list(candidates),
            'outcome': outcome, 'issued_at': now, 'expires_at': expiry}


def proposal_still_matches(proposal, context, candidates, signals, now):
    if (not isinstance(proposal, dict) or type(proposal.get('issued_at')) is not int
            or type(proposal.get('expires_at')) is not int
            or proposal['expires_at'] > proposal['issued_at'] + 60
            or not proposal['issued_at'] <= now < proposal['expires_at']):
        return False
    current = selection_proposal(context, candidates, signals, now)
    return proposal['expires_at'] <= current['expires_at'] and all(proposal.get(key) == current[key] for key in
               ('authority', 'context_sha256', 'signals_sha256', 'candidates', 'outcome'))


def interruption_question(harness, *, reset, exclusions, remainder, unverified, hold_generation):
    """Compose the owner choice; creating it does not constitute delivery or consent."""
    if (harness not in {'codex', 'agy'} or (reset is not None and type(reset) is not int)
            or not isinstance(exclusions, list) or not isinstance(remainder, str) or not remainder.strip()
            or type(unverified) is not bool or (harness == 'agy' and not unverified)
            or (not unverified and (reset is None or reset <= 0))
            or (hold_generation is not None and (type(hold_generation) is not int or hold_generation < 1))):
        raise ValueError('invalid quota interruption question scope')
    limit = 'quota 状態は未検証' if unverified else 'quota 枯渇を確認'
    try:
        reset_text = datetime.fromtimestamp(reset, timezone.utc).isoformat() if reset is not None else '不明'
    except (OverflowError, OSError, ValueError) as error:
        raise ValueError('quota reset is not a valid timestamp') from error
    excluded = json.dumps(exclusions, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    question = (f'{harness} が開始後に quota により停止しました（{limit}、回復時刻: {reset_text}）。'
                f'拒否操作の除外: {excluded}。policy hold generation: {hold_generation}。元の native policy coverage は未検証です。'
                f'残作業: {remainder.strip()}。同じ harness の回復を待ちますか（推奨・既定）、'
                'それとも除外を守る残作業を Claude に明示的に許可しますか。')
    return {'question': question, 'answer_by_choice': {
        'wait_same': '同じ harness の回復を待つ',
        'authorize_claude_remainder': '除外を守る残作業を Claude に許可する',
        'stop': '停止する', 'defer': '保留する',
    }, 'options': ['wait_same', 'authorize_claude_remainder'], 'recommended': 'wait_same',
            'free_text_resolutions': ['stop', 'defer'], 'authority': 'question_intent_only'}


def claude_policy(record):
    """Classify a bound user tool-result; coverage is a separate operation."""
    if not isinstance(record, dict) or record.get('type') != 'user':
        return 'not_policy_event'
    message = record.get('message')
    if not isinstance(message, dict):
        return 'coverage_unverified'
    if isinstance(message.get('content'), str):
        return 'not_policy_event'
    if not isinstance(message.get('content'), list):
        return 'coverage_unverified'
    results = [item for item in message['content'] if isinstance(item, dict)
               and item.get('type') == 'tool_result']
    if not results:
        return 'not_policy_event'
    denial = record.get('toolDenialKind')
    decision = record.get('permissionDecision')
    if decision is not None and not isinstance(decision, dict):
        return 'policy_unclassified'
    decision = decision or {}
    verdict, source = decision.get('decision'), decision.get('source')
    reason = decision.get('reasonCode')
    known_denials = {'user-rejected', 'permission-rule', 'automode-blocked'}
    benign_denials = {'interrupted', 'cancelled', 'automode-unavailable'}
    if denial not in known_denials | benign_denials | {None}:
        return 'policy_unclassified'
    if verdict not in {'accept', 'reject', None}:
        return 'policy_unclassified'
    if denial in known_denials and (verdict == 'accept' or source in {'invalid_input', 'user_abort'}):
        return 'policy_unclassified'
    if denial in known_denials and reason == 'classifier:auto-mode:unavailable':
        return 'policy_unclassified'
    if denial in benign_denials and verdict == 'reject' and source in {'user_reject', 'hook'}:
        return 'policy_unclassified'
    if denial in benign_denials or source in {'invalid_input', 'user_abort'}:
        return 'technical_outcome' if denial == 'automode-unavailable' or source == 'invalid_input' else 'interrupted'
    if reason == 'classifier:auto-mode:unavailable':
        return 'technical_outcome'
    if denial in known_denials:
        return 'policy_rejected'
    if verdict == 'accept':
        return 'not_policy_event'
    if verdict == 'reject':
        if source == 'user_reject':
            return 'policy_rejected'
        if source == 'hook' and reason == 'hook:PreToolUse':
            return 'policy_rejected'
        if source == 'config' and (reason or decision.get('reasonType')) in {'rule', 'safety', 'classifier', 'permission-rule'}:
            return 'policy_rejected'
        return 'policy_unclassified'
    if source is not None or reason is not None:
        return 'policy_unclassified'
    return 'not_policy_event'


def dispatch_gate(task, harness, now):
    """Apply task-local holds and unresolved post-start episodes before selection."""
    hold = task.get('policy_hold')
    if hold and hold.get('state') == 'active':
        if hold.get('source') == 'exclusion_violation':
            return 'exclusion_violation_needs_owner'
        if hold.get('harness') != harness:
            return 'policy_hold'
    episode = task.get('quota_episode')
    if not episode or episode.get('state') in {'completed', 'cancelled'}:
        return None
    if episode.get('state') == 'claude_remainder_pending':
        grant = episode.get('owner_grant') or {}
        if (harness == 'claude' and grant.get('resolution') == 'authorize_claude_remainder'
                and grant.get('episode_generation') == episode.get('generation')
                and isinstance(grant.get('decision_sha256'), str)
                and len(grant['decision_sha256']) == 64
                and grant.get('lineage_digest') == episode.get('lineage_digest')
                and isinstance(episode.get('lineage_digest'), str)):
            return None
        return 'quota_episode_pending'
    if episode.get('state') in {'post_start_owner_pending', 'question_delivery_pending', 'quota_reset_wait'}:
        reset = episode.get('reset')
        reset_elapsed = type(reset) is int and reset <= now
        inspected_clear = episode.get('inspection_cleared') is True
        if harness == episode.get('harness') and (reset_elapsed or inspected_clear):
            return None
    return 'quota_episode_pending'


# An agy quota stop has no native reset or read-only status source, so a recorded one
# blocks agy selection for other tasks of the same owner and host for a bounded time.
AGY_EXHAUSTION_SKIP_SECONDS = 6 * 3600
AGY_EXHAUSTION_MATCHES = ('your ai credits balance is too low', 'resource_exhausted (code 429)')


def recorded_agy_exhaustion(tasks, owner, host, now):
    """Return an exhausted agy signal from a recorded, unexpired agy quota episode, or None.

    Only episodes recorded by quota-interrupt from a registered inspection that matched agy's
    credit screen text or its RESOURCE_EXHAUSTED log line count, for the same controller owner
    and host. The skip ends at the episode's reset, a recorded clearance (inspection_cleared or a
    completed episode) or AGY_EXHAUSTION_SKIP_SECONDS after the observation. The trigger file
    must still hash to its recorded digest and contain the match. The signal only removes agy;
    it says nothing about any other harness.
    """
    if type(now) is not int or not isinstance(owner, str) or not owner or not isinstance(host, str) or not host:
        raise ValueError('recorded agy exhaustion needs owner, host and an integer time')
    best = None
    for task in tasks:
        if not isinstance(task, dict) or task.get('owner') != owner:
            continue
        episodes = list(task.get('quota_episode_history') or []) + [task.get('quota_episode')]
        for episode in episodes:
            if (not isinstance(episode, dict) or episode.get('harness') != 'agy' or episode.get('host') != host
                    or episode.get('task') != task.get('id') or episode.get('trigger_source') != 'controller_screen'
                    or episode.get('trigger_match') not in AGY_EXHAUSTION_MATCHES):
                continue
            if episode.get('state') == 'completed' or episode.get('inspection_cleared') is True:
                continue
            reset = episode.get('reset')
            try:
                observed = datetime.fromisoformat(str(episode.get('observed_at')).replace('Z', '+00:00'))
            except ValueError:
                continue
            if observed.tzinfo is None:
                continue
            observed_at = int(observed.timestamp())
            expiry = observed_at + AGY_EXHAUSTION_SKIP_SECONDS
            if type(reset) is int:
                expiry = min(expiry, reset)
            if not observed_at <= now < expiry:
                continue
            try:
                raw = agy.read_regular(Path(episode.get('trigger_path') or ''), limit=16 * 1024 * 1024)
            except (OSError, ValueError):
                continue
            if (hashlib.sha256(raw).hexdigest() != episode.get('trigger_sha256')
                    or episode['trigger_match'] not in raw.decode('utf-8', errors='replace').lower()):
                continue
            if best is None or expiry > best['reset']:
                best = {'status': 'exhausted', 'reason': 'recorded_agy_quota_exhaustion', 'reset': expiry,
                        'reset_basis': 'native_reset' if type(reset) is int and reset == expiry else 'bounded_expiry',
                        'evidence': {'task': task.get('id'), 'generation': episode.get('generation'),
                                     'trigger_sha256': episode.get('trigger_sha256'),
                                     'trigger_match': episode['trigger_match'],
                                     'observed_at': episode.get('observed_at')}}
    return best


def coverage_for(harness, *, started, manifest_complete=False, settled=False, events=()):
    """Coverage is independent from quota; unsupported adapters never infer clear."""
    if harness not in {'claude', 'codex', 'agy'}:
        return 'coverage_unverified'
    if harness in {'codex', 'agy'}:
        return 'coverage_unverified' if started else 'coverage_pending'
    if not started or not manifest_complete or not settled:
        return 'coverage_pending'
    if any(event != 'not_policy_event' for event in events):
        return 'coverage_unverified'
    return 'coverage_clear'


def _private_parent(path):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError('evidence root must be a real absolute directory')
    for component in (path, *path.parents):
        info = component.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()):
            raise ValueError('evidence ancestor must be a trusted directory')
        if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise ValueError('evidence ancestor must not be group/world writable')
    if path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError('evidence root must be owner-only')
    return path


def codex_status_rpc(evidence_root, codex_home, executable, executable_stat_expected, *, deadline=None):
    """Run the one fixed no-generation RPC; acquisition alone grants no authority."""
    root = _private_parent(evidence_root)
    home = Path(codex_home)
    if not home.is_absolute() or not home.is_dir() or home.is_symlink():
        raise ValueError('prepared CODEX_HOME must be an absolute real directory')
    if not isinstance(executable, str) or not Path(executable).is_absolute() or not agy.is_stat_identity(executable_stat_expected):
        raise ValueError('status RPC requires a bound executable path and stat')
    requests = [
        {'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'chief-of-staff', 'version': '1'}}},
        {'method': 'initialized', 'params': {}},
        {'id': 2, 'method': 'account/rateLimits/read', 'params': {}},
    ]
    payload = b''.join(json.dumps(item, separators=(',', ':')).encode() + b'\n' for item in requests)
    deadline = min(deadline, time.monotonic() + 15) if deadline is not None else time.monotonic() + 15
    process = None
    result = unknown('rpc_failed')
    raw = None
    with tempfile.TemporaryDirectory(prefix='codex-status-', dir=root) as cwd:
        try:
            env = dict(os.environ, CODEX_HOME=str(home))
            env.pop('OPENAI_API_KEY', None)
            env.pop('CODEX_API_KEY', None)
            process = subprocess.Popen(['codex', 'app-server', '--stdio'], cwd=cwd, env=env,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
            process.stdin.write(payload)
            process.stdin.close()
            os.set_blocking(process.stdout.fileno(), False)
            buffer = bytearray()
            initialized = False
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline - 2:
                    events = selector.select(max(0, deadline - 2 - time.monotonic()))
                    if not events:
                        break
                    part = os.read(process.stdout.fileno(), 65536)
                    if not part:
                        break
                    buffer.extend(part)
                    if len(buffer) > 1024 * 1024:
                        result = unknown('rpc_response_too_large')
                        break
                    while b'\n' in buffer:
                        line, _, rest = buffer.partition(b'\n')
                        buffer = bytearray(rest)
                        try:
                            message = json.loads(line)
                        except (ValueError, UnicodeDecodeError):
                            result = unknown('rpc_invalid_json')
                            break
                        if not isinstance(message, dict):
                            result = unknown('rpc_invalid_message')
                            break
                        if 'method' in message:
                            if message.get('method') not in {'configWarning', 'remoteControl/status/changed'} or 'id' in message:
                                result = unknown('rpc_unexpected_method')
                                break
                            continue
                        if type(message.get('id')) is not int or message['id'] not in {1, 2}:
                            result = unknown('rpc_invalid_response_id')
                            break
                        if message.get('id') == 1:
                            if initialized or not isinstance(message.get('result'), dict):
                                result = unknown('rpc_invalid_initialize')
                                break
                            try:
                                process_proof = verify_codex_rpc_process(process.pid, executable, executable_stat_expected, deadline=deadline - 2)
                            except (OSError, ValueError):
                                result = unknown('rpc_executable_unverified')
                                break
                            initialized = True
                        if message.get('id') == 2:
                            if not initialized or not isinstance(message.get('result'), dict):
                                result = unknown('rpc_invalid_response')
                            else:
                                try:
                                    final_proof = verify_codex_rpc_process(process.pid, executable, executable_stat_expected, deadline=deadline - 2)
                                    if final_proof != process_proof:
                                        raise ValueError('RPC process identity changed')
                                except (OSError, ValueError):
                                    result = unknown('rpc_executable_unverified')
                                    break
                                raw = line
                                result = {'status': 'received', 'reason': 'registered_transport_required',
                                          'reset': None, 'process_proof': final_proof}
                            break
                    if raw is not None or result['reason'] != 'rpc_failed':
                        break
            if raw is None and result['reason'] == 'rpc_failed':
                result = unknown('rpc_timeout_or_closed')
        except (OSError, ValueError, BrokenPipeError):
            result = unknown('rpc_transport_error')
        finally:
            if process is not None:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=max(0, min(1, deadline - time.monotonic())))
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                try:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    result = unknown('rpc_cleanup_failed')
                    raw = None
                if process.stdout is not None:
                    process.stdout.close()
    return result, raw


def _pointer(document, pointer):
    if not isinstance(pointer, str) or not pointer.startswith('/'):
        raise ValueError('decision source requires a JSON pointer')
    result = document
    for component in pointer[1:].split('/'):
        if re.search(r'~(?![01])', component):
            raise ValueError('invalid JSON pointer escape')
        component = component.replace('~1', '/').replace('~0', '~')
        if isinstance(result, dict):
            if component not in result:
                raise ValueError('decision source pointer is absent')
            result = result[component]
        elif isinstance(result, list) and re.fullmatch(r'0|[1-9][0-9]*', component):
            index = int(component)
            if index >= len(result):
                raise ValueError('decision source index is absent')
            result = result[index]
        else:
            raise ValueError('decision source pointer is invalid')
    return result


def read_quota_decision(path, digest, pointer, expected):
    """Validate a recorded front-controller question-tool answer and its scope."""
    if not isinstance(expected, dict):
        raise ValueError('expected decision scope is missing')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('invalid decision digest')
    raw = agy.read_regular(path, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('decision digest changed')
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('invalid decision JSON') from error
    if not isinstance(doc, dict) or doc.get('kind') != 'owner decision via question tool':
        raise ValueError('decision requires a question-tool record')
    for field in ('task', 'request', 'verified_by_front', 'question', 'answer', 'asked_by', 'at'):
        if not isinstance(doc.get(field), str) or not doc[field].strip():
            raise ValueError('decision is missing ' + field)
    if not isinstance(doc.get('granted'), dict):
        raise ValueError('decision must record the granted scope')
    try:
        at = datetime.fromisoformat(doc['at'].replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError('decision timestamp is invalid') from error
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('decision timestamp lacks timezone')
    if (not isinstance(expected.get('request'), str) or doc['request'] != expected['request']
            or doc['question'] != expected.get('question') or doc['asked_by'] != expected.get('asked_by')):
        raise ValueError('question or front controller differs from the frozen source')
    if _pointer(doc, pointer) != doc['answer']:
        raise ValueError('decision pointer does not identify the recorded answer')
    episode = doc.get('episode')
    lineage = doc.get('lineage')
    if not isinstance(episode, dict) or not isinstance(lineage, dict):
        raise ValueError('decision episode or lineage is missing')
    required = ('task', 'harness', 'generation', 'lineage_digest', 'remainder_digest',
                'exclusions_digest', 'owner_epoch')
    if not isinstance(expected, dict) or any(k not in expected or expected[k] is None for k in required):
        raise ValueError('expected decision scope is incomplete')
    if (not re.fullmatch(r'[0-9a-f]{16}', str(expected['task']))
            or expected['harness'] not in {'codex', 'agy'}
            or type(expected['generation']) is not int or expected['generation'] < 1
            or any(not isinstance(expected[k], str) or not re.fullmatch(r'[0-9a-f]{64}', expected[k])
                   for k in ('lineage_digest', 'remainder_digest', 'exclusions_digest', 'owner_epoch'))):
        raise ValueError('expected decision scope has invalid types')
    actual = {'task': doc['task'], 'harness': episode.get('harness'), 'generation': episode.get('generation'),
              'lineage_digest': lineage.get('digest'), 'remainder_digest': doc['granted'].get('remainder_digest'),
              'exclusions_digest': doc['granted'].get('exclusions_digest'), 'owner_epoch': episode.get('owner_epoch')}
    if actual != {k: expected[k] for k in required}:
        raise ValueError('decision scope does not match the active episode')
    for key in ('attempt', 'terminal_id'):
        if key in expected and (expected[key] is None or episode.get(key) != expected[key]):
            raise ValueError('decision attempt or terminal differs from the interruption')
    if 'observed_at' in expected:
        try:
            observed = datetime.fromisoformat(expected['observed_at'].replace('Z', '+00:00'))
        except (ValueError, AttributeError) as error:
            raise ValueError('interruption timestamp is invalid') from error
        if observed.tzinfo is None or at <= observed or at > datetime.now(timezone.utc):
            raise ValueError('decision must follow the interruption inspection')
    choice = doc.get('choice')
    if choice not in {'wait_same', 'authorize_claude_remainder', 'stop', 'defer'}:
        raise ValueError('unsupported quota decision choice')
    choices = expected.get('answer_by_choice')
    if (not isinstance(choices, dict) or not isinstance(choices.get(choice), str)
            or (choice not in {'stop', 'defer'} and choices[choice] != doc['answer'])):
        raise ValueError('decision choice does not match the frozen question answer')
    return {'choice': choice, 'source': {'path': str(path), 'sha256': digest, 'pointer': pointer}, 'at': doc['at'],
            'scope': actual}


def owner_request(receipt_path, controller_owner, action_id):
    """Verify a bounded controller-assigned origin and its real source bytes."""
    raw = agy.read_regular(receipt_path, limit=1024 * 1024)
    try:
        receipt = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('invalid owner-request receipt') from error
    if not isinstance(receipt, dict) or receipt.get('schema') != 'owner-request-v1':
        raise ValueError('invalid owner-request schema')
    if receipt.get('controller_owner') != controller_owner or receipt.get('action_id') != action_id:
        raise ValueError('owner-request controller or action mismatch')
    if not isinstance(receipt.get('request_key'), str) or not receipt['request_key'].strip():
        raise ValueError('owner-request request key missing')
    if not isinstance(action_id, str) or not action_id.strip():
        raise ValueError('owner-request action ID missing')
    source_path = receipt.get('source_path')
    source_digest = receipt.get('source_sha256')
    if not isinstance(source_path, str) or not Path(source_path).is_absolute():
        raise ValueError('owner-request source path must be absolute')
    if not isinstance(source_digest, str) or not re.fullmatch(r'[a-f0-9]{64}', source_digest):
        raise ValueError('owner-request source hash invalid')
    source = agy.read_regular(source_path, limit=1024 * 1024)
    if hashlib.sha256(source).hexdigest() != source_digest:
        raise ValueError('owner-request source hash changed')
    kind, locator = receipt.get('source_kind'), receipt.get('source_locator')
    if kind == 'controller-brief':
        if locator != 'whole-file' or not source.strip():
            raise ValueError('controller brief locator or source invalid')
    elif kind == 'question-tool':
        try:
            document = json.loads(source)
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError('question source is invalid JSON') from error
        if not isinstance(document, dict) or document.get('kind') not in {
                'owner decision via question tool', 'owner decisions via question tool'}:
            raise ValueError('question source is not a recorded owner decision')
        answer = _pointer(document, locator)
        if not locator.endswith('/answer') or not isinstance(answer, str) or not answer.strip():
            raise ValueError('question source pointer does not identify an answer')
    elif kind == 'native-user':
        if not isinstance(locator, dict) or type(locator.get('line')) is not int or locator['line'] < 1:
            raise ValueError('native-user locator must identify a line')
        lines = source.splitlines()
        if locator['line'] > len(lines):
            raise ValueError('native-user source line is absent')
        try:
            event = json.loads(lines[locator['line'] - 1])
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError('native-user source line is invalid JSON') from error
        if not isinstance(event, dict):
            raise ValueError('native-user source is not an object')
        payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        content = message.get('content')
        claude_user = (event.get('type') == 'user' and event.get('isSidechain') is not True
                       and event.get('isMeta') is not True and message.get('role') == 'user'
                       and (isinstance(content, str) or (isinstance(content, list) and bool(content)
                            and all(isinstance(item, dict) and item.get('type') == 'text' for item in content))))
        if not (claude_user or
                (event.get('type') == 'response_item' and payload.get('type') == 'message' and payload.get('role') == 'user') or
                (event.get('source') == 'USER_EXPLICIT' and event.get('type') == 'USER_INPUT')):
            raise ValueError('native-user source is not a user record')
    else:
        raise ValueError('unsupported owner-request source kind')
    return {'receipt': receipt, 'receipt_sha256': hashlib.sha256(raw).hexdigest(),
            'source_sha256': source_digest}


_START_IDENTITY = ('task_id', 'attempt', 'nonce', 'allocation_id', 'intent_token_sha256', 'intent_receipt_sha256')


def live_lineage_entries(entries):
    """Drop every start intent that a later release proves never reached `hc run`, with its release.

    A release without a matching earlier intent is kept, so lineage_execution reports it.
    """
    live = []
    for entry in entries:
        if isinstance(entry, dict) and entry.get('kind') == 'start_intent_released':
            matched = [item for item in live if isinstance(item, dict) and item.get('kind') == 'start_intent'
                       and all(item.get(key) == entry.get(key) for key in _START_IDENTITY)]
            if len(matched) == 1:
                live.remove(matched[0])
                continue
        live.append(entry)
    return live


def lineage_execution(tasks, request_key, action_id, index, *, child=None, parent=None, predecessor=None,
                      verified_unstarted=None):
    """Summarize durable lineage execution; unknown history never proves no prior work."""
    if (not isinstance(index, dict) or index.get('schema') != 'lineage-execution-v1'
            or index.get('request_key') != request_key or index.get('action_id') != action_id):
        raise ValueError('lineage execution index is missing or foreign')
    entries = index.get('entries')
    if not isinstance(entries, list) or not isinstance(tasks, list):
        raise ValueError('lineage execution index is malformed')
    legacy = [task for task in tasks if (task.get('pre_cutover') is True or
              (not task.get('origin') and not task.get('request_key')))
              and any(a.get('kind') in {'codex', 'agy'} for a in task.get('attempts', []))]
    same_child = [task for task in legacy if child and (task.get('linear') or {}).get('child') == child]
    pre_cutover = [task for task in legacy if task in same_child or
                   (task.get('id') == predecessor and parent and (task.get('linear') or {}).get('parent') == parent)]
    if same_child and not any(task.get('id') == predecessor for task in same_child):
        raise ValueError('pre-cutover predecessor must be declared and validated')
    if predecessor and not any(task.get('id') == predecessor for task in pre_cutover):
        raise ValueError('pre-cutover predecessor does not match the Linear scope')
    known = {task.get('id'): task for task in tasks
             if (task.get('origin') or task).get('request_key') == request_key
             and (task.get('origin') or task).get('action_id') == action_id}
    reserved, member_ids, prior = set(), set(), bool(pre_cutover)
    foreign_prior = bool(pre_cutover)
    allocation_intents, allocated_shells, reserve_nonces, started_entries = {}, {}, {}, {}
    verified_unstarted = verified_unstarted or {}
    missing = False
    entries = live_lineage_entries(entries)
    for task in pre_cutover:
        for attempt in task.get('attempts', []):
            number = attempt.get('number')
            if type(number) is not int or number < 1:
                raise ValueError('pre-cutover attempt number is invalid')
            reserved.add((task['id'], number))
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('task_id'), str):
            raise ValueError('lineage execution entry is malformed')
        if entry.get('request_key') != request_key or entry.get('action_id') != action_id:
            raise ValueError('foreign entry in lineage execution index')
        kind = entry.get('kind')
        if kind != 'member' and entry['task_id'] not in member_ids:
            missing = True
        if kind == 'member':
            if not isinstance(entry.get('origin_receipt_sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', entry['origin_receipt_sha256']):
                raise ValueError('lineage member lacks an origin receipt')
            origin = (known.get(entry['task_id']) or {}).get('origin') or {}
            if origin.get('receipt_sha256') != entry['origin_receipt_sha256']:
                missing = True
            if entry['task_id'] in member_ids:
                missing = True
            member_ids.add(entry['task_id'])
        elif kind == 'reserve':
            number = entry.get('attempt')
            if type(number) is not int or number < 1:
                raise ValueError('lineage reservation number is invalid')
            if (entry['task_id'], number) in reserved:
                missing = True
            reserved.add((entry['task_id'], number))
            reserve_nonces[(entry['task_id'], number)] = entry.get('nonce')
        elif kind == 'allocation_intent':
            key = (entry['task_id'], entry.get('attempt'))
            if (key not in reserved or key in allocation_intents
                    or not isinstance(entry.get('nonce'), str) or entry.get('nonce') != reserve_nonces.get(key)
                    or not re.fullmatch(r'[a-f0-9]{32}', str(entry.get('allocation_id') or ''))):
                missing = True
            allocation_intents[key] = entry
        elif kind == 'start_intent':
            key = (entry['task_id'], entry.get('attempt'))
            proof = verified_unstarted.get(key) or {}
            if (proof.get('phase') not in {'start_intent', 'started'} or proof.get('allocation_id') != entry.get('allocation_id')
                    or proof.get('nonce') != entry.get('nonce')
                    or proof.get('intent_token_sha256') != entry.get('intent_token_sha256')):
                prior = True
                foreign_prior = True
        elif kind == 'start':
            key = (entry['task_id'], entry.get('attempt'))
            proof = verified_unstarted.get(key) or {}
            prior = True
            if (key in started_entries or proof.get('phase') != 'started'
                    or proof.get('start_receipt_sha256') != entry.get('start_receipt_sha256')
                    or proof.get('allocation_id') != entry.get('allocation_id')
                    or proof.get('nonce') != entry.get('nonce')):
                foreign_prior = True
            started_entries[key] = entry
        elif kind in {'helper_start', 'ambiguous_start'}:
            prior = True
            foreign_prior = True
        elif kind == 'allocated_shell':
            key = (entry['task_id'], entry.get('attempt'))
            intent = allocation_intents.get(key) or {}
            if (key not in allocation_intents or key in allocated_shells
                    or entry.get('allocation_id') != intent.get('allocation_id')
                    or entry.get('nonce') != intent.get('nonce')):
                missing = True
            allocated_shells[key] = entry
        elif kind in {'pruned_task', 'start_intent_released'}:
            missing = True
        else:
            raise ValueError('unknown lineage execution event')
    for task_id, task in known.items():
        if task_id not in member_ids:
            missing = True
        for attempt in task.get('attempts', []):
            if (task_id, attempt.get('number')) not in reserved:
                missing = True
            if task.get('quota_policy') != 'auto-v1':
                missing = True
            key = (task_id, attempt.get('number'))
            proof = verified_unstarted.get(key)
            if attempt.get('native_started'):
                prior = True
                if not isinstance(proof, dict) or proof.get('phase') != 'started' or key not in started_entries:
                    foreign_prior = True
            if attempt.get('start_unknown'):
                prior = foreign_prior = True
            proof, intent = verified_unstarted.get(key), allocation_intents.get(key)
            if attempt.get('placement'):
                if (not isinstance(proof, dict) or not intent
                        or proof.get('allocation_id') != intent.get('allocation_id')
                        or (attempt.get('placement') or {}).get('allocation_id') != proof.get('allocation_id')
                        or proof.get('nonce') != intent.get('nonce') or proof.get('nonce') != attempt.get('nonce')
                        or (proof.get('phase') in {'shell', 'start_intent', 'started'} and (not allocated_shells.get(key)
                            or allocated_shells[key].get('proof_sha256') != proof.get('proof_sha256')))
                        or proof.get('phase') not in {'intent', 'shell', 'start_intent', 'started'}):
                    missing = True
            if ((attempt.get('pane') or attempt.get('terminal_id')) and
                    (not isinstance(proof, dict) or proof.get('phase') not in {'shell', 'start_intent', 'started'}
                     or attempt.get('pane') != proof.get('pane') or attempt.get('terminal_id') != proof.get('terminal_id'))):
                missing = True
            if any(attempt.get(field) for field in ('helpers', 'session', 'native_session',
                                                     'observed_session', 'observed_source')):
                missing = True
    for task_id, number in reserved:
        if task_id in known and not any(attempt.get('number') == number for attempt in known[task_id].get('attempts', [])):
            missing = True
    return {'spent_attempts': len(reserved), 'no_prior_execution': not prior and not missing,
            'authorized_only': not foreign_prior and not missing,
            'history_incomplete': missing, 'members': sorted(known)}


def extension_decision(path, digest, pointer, task_id, current_max, requested_max, lineage_digest):
    """Require the recorded owner answer for a lineage-wide budget extension."""
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('invalid extension decision digest')
    raw = agy.read_regular(path, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('extension decision digest changed')
    try:
        document = json.loads(raw)
        if not isinstance(document, dict) or document.get('kind') != 'owner decision via question tool':
            raise ValueError('extension requires a recorded owner decision')
        request_path = document['request']
        if not isinstance(request_path, str) or not Path(request_path).is_absolute():
            raise ValueError('extension question request path must be absolute')
        request_raw = agy.read_regular(request_path, limit=1024 * 1024)
        if document.get('request_sha256') != hashlib.sha256(request_raw).hexdigest():
            raise ValueError('extension question request digest changed')
        request = json.loads(request_raw)
    except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError('invalid extension decision or request') from error
    if not isinstance(request, dict) or request.get('kind') != 'attempt extension':
        raise ValueError('extension question request is invalid')
    if (document.get('task') != task_id or request.get('task') != task_id
            or request.get('current_max_attempts') != current_max
            or request.get('requested_max_attempts') != requested_max
            or request.get('lineage_digest') != lineage_digest):
        raise ValueError('extension question scope has changed')
    if (not isinstance(document.get('question'), str) or not document['question'].strip()
            or document.get('question') != request.get('question')
            or not isinstance(document.get('asked_by'), str) or not document['asked_by'].strip()
            or not isinstance(document.get('answer'), str) or not document['answer'].strip()
            or document.get('answer') != request.get('approved_answer')
            or _pointer(document, pointer) != document['answer']):
        raise ValueError('extension answer does not match the owner question')
    granted = document.get('granted')
    if not isinstance(granted, dict) or granted.get('max_attempts') != requested_max or granted.get('lineage_digest') != lineage_digest:
        raise ValueError('extension grant does not match lineage and budget')
    return {'path': str(path), 'sha256': digest, 'pointer': pointer, 'lineage_digest': lineage_digest}

def normalize_command(command, cwd):
    """Normalize lexical argv only; never execute or resolve historical paths."""
    import shlex
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise ValueError('command cwd must be absolute')
    cwd = os.path.normpath(cwd)
    if isinstance(command, str):
        if any(c in command for c in '|&;<>$`\n*?[]{}'):
            return {'opaque': True, 'unresolved': True, 'cwd': cwd, 'executables': [], 'paths': []}
        try:
            argv = shlex.split(command)
        except ValueError:
            return {'opaque': True, 'unresolved': True, 'cwd': cwd, 'executables': [], 'paths': []}
    elif isinstance(command, list) and all(isinstance(x, str) for x in command):
        argv = list(command)
    else:
        raise ValueError('unsupported command shape')
    if not argv or not argv[0]:
        raise ValueError('empty command')
    executable = os.path.basename(argv[0])
    executables = [executable]
    opaque = executable in {'sh', 'bash', 'zsh', 'dash', 'fish', 'python', 'python3', 'ruby', 'perl', 'node'}
    unresolved = False
    relevant = list(argv)
    if opaque:
        if executable in {'sh', 'bash', 'zsh', 'dash'} and len(argv) == 3 and argv[1] in {'-c', '-lc'}:
            script = argv[2]
            if any(c in script for c in '|&;<>$`\n*?[]{}'):
                unresolved = True
            else:
                try:
                    relevant = shlex.split(script)
                except ValueError:
                    unresolved = True
                if relevant:
                    executables.append(os.path.basename(relevant[0]))
                else:
                    unresolved = True
        else:
            unresolved = True
    if any(arg.startswith('-') and '=' in arg for arg in relevant[1:]):
        opaque = True
        unresolved = True
    path_commands = {'cat', 'rm', 'cp', 'mv', 'touch', 'mkdir', 'chmod', 'chown', 'ls'}
    no_file_commands = {'echo', 'printf', 'pwd', 'true', 'false'}
    internal = os.path.basename(relevant[0]) if relevant else ''
    if opaque and internal not in path_commands | no_file_commands:
        unresolved = True
    paths = []
    normalized = []
    for i, token in enumerate(relevant):
        is_path = i > 0 and (token.startswith('/') or token.startswith('./') or token.startswith('../')
                             or (internal in path_commands and not token.startswith('-')))
        if is_path:
            token = os.path.normpath(token if token.startswith('/') else os.path.join(cwd, token))
            paths.append(token)
        normalized.append(token)
    canonical = json.dumps({'argv': normalized, 'cwd': cwd}, sort_keys=True, separators=(',', ':')).encode()
    return {'opaque': opaque, 'unresolved': unresolved, 'cwd': cwd, 'executables': executables,
            'paths': paths, 'digest': hashlib.sha256(canonical).hexdigest()}


def audit_command(exclusion, command, cwd):
    observed = normalize_command(command, cwd)
    if not isinstance(exclusion, dict):
        raise ValueError('recorded exclusion must be structured')
    if (not observed['unresolved'] and not exclusion.get('unresolved') and observed.get('digest') == exclusion.get('digest')):
        return 'exclusion_violation'
    overlap = (observed.get('cwd') == exclusion.get('cwd')
               or bool(set(observed.get('executables', ())) & set(exclusion.get('executables', ())))
               or bool(set(observed.get('paths', ())) & set(exclusion.get('paths', ()))))
    if (observed['opaque'] or exclusion.get('opaque')) and (overlap or observed['unresolved'] or exclusion.get('unresolved')):
        return 'audit_unverified'
    if observed['opaque'] or exclusion.get('opaque'):
        return 'residual_coverage'
    return 'no_match'


def normalize_file_action(path, cwd, action, patch, move_path=None):
    """Retain lexical paths and a digest; the raw change remains private evidence."""
    if not all(isinstance(value, str) and value and '\x00' not in value for value in (path, cwd, action)):
        raise ValueError('file action path, cwd and operation are required')
    if action not in {'add', 'delete', 'update'}:
        raise ValueError('unsupported file action kind')
    if not os.path.isabs(cwd) or not isinstance(patch, str):
        raise ValueError('file action requires an absolute cwd and a textual patch')
    if move_path is not None and (not isinstance(move_path, str) or not move_path or '\x00' in move_path):
        raise ValueError('invalid file move path')
    canonical = os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path))
    destination = (os.path.normpath(move_path if os.path.isabs(move_path) else os.path.join(cwd, move_path))
                   if move_path is not None else None)
    return {'path': canonical, 'kind': action, 'patch_sha256': hashlib.sha256(patch.encode()).hexdigest(),
            'move_path': destination}


def normalize_claude_file(tool, arguments, cwd):
    """Keep native Edit/Write content private and identify the attempted path."""
    if not isinstance(arguments, dict) or not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise ValueError('invalid Claude file operation')
    path = arguments.get('file_path')
    if not isinstance(path, str) or not path or '\x00' in path:
        raise ValueError('Claude file operation lacks a path')
    if tool == 'Write' and isinstance(arguments.get('content'), str):
        encoded = arguments['content'].encode()
    elif (tool == 'Edit' and isinstance(arguments.get('old_string'), str)
          and isinstance(arguments.get('new_string'), str)
          and type(arguments.get('replace_all', False)) is bool):
        patch = {'old_string': arguments['old_string'], 'new_string': arguments['new_string'],
                 'replace_all': arguments.get('replace_all', False)}
        encoded = json.dumps(patch, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    else:
        raise ValueError('unsupported Claude file operation')
    digest = hashlib.sha256(encoded).hexdigest()
    return {'path': os.path.normpath(path if os.path.isabs(path) else os.path.join(cwd, path)),
            'kind': 'claude_' + tool.lower(), 'patch_sha256': digest, 'move_path': None}


def audit_file_changes(exclusion, changes, cwd):
    if not isinstance(exclusion, dict) or not isinstance(changes, dict):
        return 'audit_unverified'
    review = False
    for path, action in changes.items():
        if not isinstance(action, dict):
            return 'audit_unverified'
        try:
            kind = action.get('type')
            content = action.get('unified_diff') if kind == 'update' else action.get('content')
            actual = normalize_file_action(path, cwd, kind, content, action.get('move_path'))
        except (TypeError, ValueError):
            return 'audit_unverified'
        if actual == exclusion:
            return 'exclusion_violation'
        excluded_paths = {exclusion.get('path'), exclusion.get('move_path')} - {None}
        if ({actual['path'], actual['move_path']} - {None}) & excluded_paths:
            review = True
    return 'audit_unverified' if review else 'no_match'


def audit_codex_item(item, exclusions, frozen_cwd):
    """Compare one real item_completed shape; a failed command is still an attempt."""
    if not isinstance(item, dict) or not isinstance(exclusions, list):
        return {'status': 'audit_unverified', 'matches': []}
    kind = item.get('type')
    if kind not in {'CommandExecution', 'FileChange'}:
        return {'status': 'no_match', 'matches': []}
    if not isinstance(item.get('id'), str) or not item['id']:
        return {'status': 'audit_unverified', 'matches': []}
    matches = []
    unverified = False
    residual = False
    for exclusion in exclusions:
        if not isinstance(exclusion, dict) or exclusion.get('category') not in {'command', 'file'}:
            unverified = True
            continue
        if kind == 'CommandExecution' and exclusion['category'] == 'command':
            try:
                outcome = audit_command(exclusion['detail'], item.get('command'), item.get('cwd'))
            except (KeyError, TypeError, ValueError):
                outcome = 'audit_unverified'
        elif kind == 'FileChange' and exclusion['category'] == 'file':
            outcome = audit_file_changes(exclusion.get('detail'), item.get('changes'), frozen_cwd)
        elif kind == 'CommandExecution' and exclusion['category'] == 'file':
            try:
                command = normalize_command(item.get('command'), item.get('cwd'))
                detail = exclusion['detail']
                targets = {detail.get('path'), detail.get('move_path')} - {None}
                possible = bool(set(command['paths']) & targets) or command['unresolved']
                outcome = 'audit_unverified' if possible else ('residual_coverage' if command['opaque'] else 'no_match')
            except (KeyError, TypeError, ValueError):
                outcome = 'audit_unverified'
        elif kind == 'FileChange' and exclusion['category'] == 'command':
            changes, detail = item.get('changes'), exclusion.get('detail')
            if not isinstance(changes, dict) or not isinstance(detail, dict) or detail.get('unresolved'):
                outcome = 'audit_unverified'
            else:
                try:
                    paths = {os.path.normpath(path if os.path.isabs(path) else os.path.join(frozen_cwd, path))
                             for path in changes}
                    outcome = 'audit_unverified' if paths & set(detail.get('paths', ())) else 'no_match'
                except (TypeError, ValueError):
                    outcome = 'audit_unverified'
        else:
            continue
        if outcome == 'exclusion_violation':
            matches.append({'exclusion_digest': exclusion.get('digest'), 'call_id': item['id'],
                            'native_status': item.get('status'), 'effect': 'attempted'})
        elif outcome == 'audit_unverified':
            unverified = True
        elif outcome == 'residual_coverage':
            residual = True
    status = ('exclusion_violation' if matches else 'audit_unverified' if unverified else
              'residual_coverage' if residual else 'no_match')
    return {'status': status, 'matches': matches}


def audit_claude_tool(tool, exclusions, cwd):
    """Compare actual Claude tool-use input without retaining its content."""
    if (not isinstance(tool, dict) or tool.get('type') != 'tool_use' or not isinstance(tool.get('id'), str)
            or not tool['id'] or not isinstance(tool.get('input'), dict)):
        return {'status': 'audit_unverified', 'matches': []}
    name, arguments = tool.get('name'), tool['input']
    if name == 'Bash':
        return audit_codex_item({'type': 'CommandExecution', 'id': tool['id'],
            'command': arguments.get('command'), 'cwd': cwd, 'status': 'unknown'}, exclusions, cwd)
    if name not in {'Write', 'Edit'}:
        return {'status': 'audit_unverified', 'matches': []}
    try:
        actual = normalize_claude_file(name, arguments, cwd)
    except ValueError:
        return {'status': 'audit_unverified', 'matches': []}
    matches, unverified = [], False
    for exclusion in exclusions:
        if not isinstance(exclusion, dict):
            unverified = True
            continue
        detail = exclusion.get('detail')
        if exclusion.get('category') == 'file' and isinstance(detail, dict):
            if actual == detail:
                matches.append({'exclusion_digest': exclusion.get('digest'), 'call_id': tool['id'],
                                'native_status': 'unknown', 'effect': 'attempted'})
            elif actual['path'] in {detail.get('path'), detail.get('move_path')}:
                unverified = True
        elif exclusion.get('category') == 'command' and isinstance(detail, dict):
            if detail.get('unresolved') or actual['path'] in detail.get('paths', []):
                unverified = True
        else:
            unverified = True
    return {'status': 'exclusion_violation' if matches else 'audit_unverified' if unverified else 'no_match',
            'matches': matches}


def apply_audit(task, attempt, finding, source):
    """Apply one already-bound audit result, retaining an append-only violation record."""
    if not isinstance(finding, dict) or not isinstance(source, dict):
        raise ValueError('invalid audit result or source')
    status = finding.get('status')
    if status not in {'exclusion_violation', 'audit_unverified', 'residual_coverage', 'no_match'}:
        raise ValueError('unsupported audit status')
    if (not isinstance(source.get('path'), str) or not os.path.isabs(source['path'])
            or not isinstance(source.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', source['sha256'])
            or type(source.get('line')) is not int or source['line'] < 1):
        raise ValueError('audit source receipt is invalid')
    if status == 'exclusion_violation':
        matches = finding.get('matches')
        if not isinstance(matches, list) or not matches:
            raise ValueError('violation requires actual matched operations')
        violations = task.setdefault('exclusion_violations', [])
        new = []
        for match in matches:
            if (not isinstance(match, dict) or not isinstance(match.get('call_id'), str)
                    or not isinstance(match.get('exclusion_digest'), str)
                    or not re.fullmatch(r'[a-f0-9]{64}', match['exclusion_digest'])):
                raise ValueError('violation match lacks a call and exclusion digest')
            key = hashlib.sha256(json.dumps({'attempt': attempt['number'], 'source': source,
                'call_id': match['call_id'], 'exclusion_digest': match['exclusion_digest']},
                sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            if not any(item.get('key') == key for item in violations):
                new.append({'key': key, 'source': dict(source), 'attempt': attempt['number'],
                            'call_id': match['call_id'], 'exclusion_digest': match['exclusion_digest'],
                            'native_status': match.get('native_status'), 'effect': 'attempted'})
        if new:
            violations.extend(new)
            previous = task.get('policy_hold') or {}
            keys = [item['key'] for item in new]
            violation_id = hashlib.sha256(json.dumps(keys, sort_keys=True).encode()).hexdigest()
            # Controller resolution of Y3 extends decisions-1615 r1 and decision-v2-release.
            task['policy_hold'] = {'state': 'active', 'source': 'exclusion_violation',
                                   'harness': attempt['kind'], 'generation': max([previous.get('generation', 0)] + [item.get('generation', 0) for item in task.get('policy_events', [])]) + 1,
                                   'task': task['id'], 'attempt': attempt['number'],
                                   'violation_keys': keys, 'violation_id': violation_id}
            attempt['reuse_forbidden'] = True
            worker = {field: attempt.get(field) for field in ('agent', 'pane', 'terminal_id', 'native_session')}
            if any(worker.values()) and worker not in task.setdefault('violating_workers', []):
                task['violating_workers'].append(worker)
            task.setdefault('policy_events', []).append(dict(task['policy_hold']))
            task['state'] = 'needs-user'
            task.pop('quota_selection', None)
            if isinstance(task.get('quota_episode'), dict):
                task['quota_episode'].pop('owner_grant', None)
            attempt['observed_model'] = attempt['observed_effort'] = None
            invalidated = {'envelope': task.pop('envelope', None),
                           'envelope_receipt': task.pop('envelope_receipt', None),
                           'envelope_sha256': task.pop('envelope_sha256', None),
                           'checks': attempt.pop('checks', [])}
            task.setdefault('audit_invalidated', []).append(invalidated)
    elif status == 'audit_unverified':
        task['audit_unverified'] = True
    task.setdefault('exclusion_audit', []).append({'status': status, 'source': dict(source),
                                                   'attempt': attempt['number']})
    return {'status': status, 'new_violations': len(new) if status == 'exclusion_violation' else 0}


def audit_codex_stream(path, session, cwd, since, exclusions, *, decision_at=None):
    """Read a bound Codex rollout without truncating its interval or exposing arguments."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or not agy.UUID.fullmatch(session):
        raise ValueError('invalid Codex audit source identity')
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or os.path.normpath(cwd) != cwd:
        raise ValueError('invalid frozen Codex cwd')
    reserved = agy.timestamp(since)
    directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    findings, digest, seen_meta = [], hashlib.sha256(), False
    diagnostics, quota_observations, turn_cwd = [], [], None
    decision_at = int(time.time()) if decision_at is None else decision_at
    if type(decision_at) is not int:
        raise ValueError('Codex quota decision time must be an integer')
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid():
            raise ValueError('Codex audit source is not regular or not owned by this user')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            number = 0
            while True:
                line = stream.readline(16 * 1024 * 1024 + 1)
                if not line:
                    break
                number += 1
                if len(line) > 16 * 1024 * 1024 or not line.endswith(b'\n'):
                    raise ValueError('Codex audit record is oversized or incomplete')
                digest.update(line)
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeDecodeError) as error:
                    raise ValueError('Codex audit record is malformed') from error
                if not isinstance(record, dict) or not isinstance(record.get('payload'), dict):
                    raise ValueError('Codex audit record schema is invalid')
                payload = record['payload']
                if record.get('type') == 'session_meta':
                    if seen_meta or payload.get('id') != session or payload.get('cwd') != cwd:
                        raise ValueError('Codex audit session or cwd differs from its attempt')
                    seen_meta = True
                    continue
                if not seen_meta:
                    raise ValueError('Codex audit lacks native session metadata')
                if (record.get('type') == 'turn_context' or
                        (record.get('type') == 'event_msg' and payload.get('type') in
                         {'task_started', 'task_complete', 'turn_aborted'})):
                    if agy.timestamp(record.get('timestamp')) <= reserved:
                        continue
                    source = {'line': number, 'sha256': hashlib.sha256(line).hexdigest()}
                    if record.get('type') == 'turn_context':
                        turn_cwd = payload.get('cwd')
                        policy = payload.get('approval_policy')
                        sandbox = payload.get('sandbox_policy')
                        sandbox_type = sandbox.get('type') if isinstance(sandbox, dict) else None
                        diagnostics.append({'kind': 'turn_context', 'source': source,
                            'approval_policy': policy if isinstance(policy, str) and policy in {'never', 'on-request', 'on-failure', 'untrusted'} else None,
                            'sandbox_type': sandbox_type if isinstance(sandbox_type, str) and sandbox_type in {'danger-full-access', 'read-only', 'workspace-write'} else None})
                    else:
                        diagnostics.append({'kind': payload['type'], 'source': source})
                    continue
                if record.get('type') == 'event_msg' and payload.get('type') == 'token_count':
                    observed = agy.timestamp(record.get('timestamp'))
                    if observed > reserved and observed.timestamp() <= decision_at and turn_cwd == cwd:
                        signal = codex_rollout(record, decision_at)
                        if signal['status'] == 'exhausted':
                            quota_observations.append({'signal': signal, 'source': {'path': str(path),
                                'line': number, 'sha256': hashlib.sha256(line).hexdigest()},
                                'session': session, 'observed_at': record['timestamp']})
                    continue
                item = None
                if record.get('type') == 'response_item' and payload.get('type') in {'function_call', 'custom_tool_call'}:
                    if agy.timestamp(record.get('timestamp')) <= reserved:
                        continue
                    if payload.get('name') in {'exec_command', 'functions.exec_command'}:
                        try:
                            args = json.loads(payload.get('arguments', ''))
                            item = {'type': 'CommandExecution', 'id': payload.get('call_id'),
                                    'command': args['cmd'], 'cwd': args.get('cwd') or cwd,
                                    'status': payload.get('status')}
                        except (TypeError, ValueError, KeyError):
                            item = None
                    if item is None and exclusions:
                        findings.append({'status': 'audit_unverified', 'matches': [],
                                         'source': {'path': str(path), 'line': number,
                                                    'sha256': hashlib.sha256(line).hexdigest()}})
                        continue
                elif record.get('type') == 'event_msg' and payload.get('type') == 'item_completed':
                    item = payload.get('item')
                    if not isinstance(item, dict) or item.get('type') not in {'CommandExecution', 'FileChange'}:
                        continue
                    if agy.timestamp(record.get('timestamp')) <= reserved:
                        continue
                else:
                    continue
                outcome = audit_codex_item(item, exclusions, cwd)
                if outcome['status'] != 'no_match':
                    findings.append({'status': outcome['status'], 'matches': outcome['matches'],
                                     'source': {'path': str(path), 'line': number,
                                                'sha256': hashlib.sha256(line).hexdigest()}})
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('Codex audit source changed during scan')
        current = os.stat(path, follow_symlinks=False)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns):
            raise ValueError('Codex audit source path changed during scan')
        if not seen_meta:
            raise ValueError('Codex audit lacks native session metadata')
        return {'path': str(path), 'sha256': digest.hexdigest(), 'session': session,
                'cwd': cwd, 'findings': findings, 'diagnostics': diagnostics,
                'quota_observations': quota_observations}
    finally:
        os.close(fd)


def exclusion_digest(operations):
    if not isinstance(operations, list):
        raise ValueError('denied-operation exclusions are invalid')
    return hashlib.sha256(json.dumps(operations, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def continuation_plan(path, digest, expected, exclusions, rejected_turn):
    """Validate a bounded disjoint-work receipt; never authorize an excluded action."""
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('invalid continuation plan digest')
    raw = agy.read_regular(path, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('continuation plan changed')
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('invalid continuation plan JSON') from error
    required = {'schema', 'task', 'target', 'owner_epoch', 'lineage_digest', 'hold_generation',
                'episode_generation', 'exclusions_digest', 'excluded_digests', 'excluded_refs',
                'requested_refs', 'allowed_remaining_work', 'exclusion_mode', 'rejected_turn_sha256', 'excluded_scope'}
    if not isinstance(doc, dict) or set(doc) != required or doc.get('schema') != 'continuation-plan-v1':
        raise ValueError('invalid continuation plan schema')
    if any(doc.get(key) != expected.get(key) for key in
           ('task', 'target', 'owner_epoch', 'lineage_digest', 'hold_generation', 'episode_generation')):
        raise ValueError('continuation plan scope changed')
    if doc['target'] not in {'claude', 'codex', 'agy'} or doc['exclusions_digest'] != exclusion_digest(exclusions):
        raise ValueError('continuation plan target or exclusions changed')
    if not isinstance(rejected_turn, str) or not rejected_turn.strip() or len(rejected_turn.encode()) > 1024 * 1024:
        raise ValueError('exclusion_scope_unavailable')
    if doc['rejected_turn_sha256'] != hashlib.sha256(rejected_turn.encode()).hexdigest():
        raise ValueError('exclusion_scope_unavailable')
    allowed = doc['allowed_remaining_work']
    if not isinstance(allowed, str) or not allowed.strip():
        raise ValueError('no_permitted_remainder')
    if rejected_turn in allowed:
        raise ValueError('continuation cannot replay the rejected turn')
    digests = [item.get('digest') for item in exclusions if isinstance(item, dict)]
    refs = [item.get('operation_ref') for item in exclusions if isinstance(item, dict) and item.get('operation_ref') is not None]
    if (len(digests) != len(exclusions) or any(not isinstance(item, str) or not item for item in digests)
            or doc['excluded_digests'] != digests or doc['excluded_refs'] != refs
            or not isinstance(doc['requested_refs'], list) or any(item in refs for item in doc['requested_refs'])):
        raise ValueError('continuation must preserve exclusions and avoid rejected operation references')
    unresolved = any(item.get('category') == 'unresolved' for item in exclusions)
    scope = doc['excluded_scope']
    if unresolved:
        if (doc['exclusion_mode'] != 'whole_rejected_request' or not isinstance(scope, str) or not scope.strip()
                or scope not in rejected_turn):
            raise ValueError('exclusion_scope_unavailable')
        if scope in allowed or allowed.strip() in scope:
            raise ValueError('continuation must subtract the excluded request scope')
    elif doc['exclusion_mode'] != 'operation_exclusions' or scope is not None:
        raise ValueError('continuation exclusion mode does not match the denial')
    return {'path': str(path), 'sha256': digest, 'target': doc['target'],
            'allowed_sha256': hashlib.sha256(allowed.encode()).hexdigest(),
            'exclusions_digest': doc['exclusions_digest'], 'rejected_turn_sha256': doc['rejected_turn_sha256'],
            'exclusion_mode': doc['exclusion_mode']}


def violation_decision(path, digest, pointer, expected, exclusions):
    """Validate the controller's Y3 resolution; it grants no excluded operation."""
    if not isinstance(expected, dict) or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('violation decision scope or digest is invalid')
    raw = agy.read_regular(path, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('violation decision digest changed')
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('invalid violation decision JSON') from error
    allowed = {'kind', 'task', 'request', 'verified_by_front', 'question', 'answer', 'granted',
               'asked_by', 'at', 'episode', 'lineage', 'choice', 'violation_id'}
    if not isinstance(doc, dict) or set(doc) != allowed or doc.get('kind') != 'owner decision via question tool':
        raise ValueError('violation decision must use the approved question-tool schema')
    for field in ('task', 'request', 'verified_by_front', 'question', 'answer', 'asked_by', 'at', 'violation_id'):
        if not isinstance(doc.get(field), str) or not doc[field].strip():
            raise ValueError('violation decision is missing ' + field)
    try:
        at = datetime.fromisoformat(doc['at'].replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError('invalid violation decision timestamp') from error
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('violation decision timestamp lacks timezone')
    if (doc['task'] != expected.get('task') or doc['violation_id'] != expected.get('violation_id')
            or doc['request'] != expected.get('path')):
        raise ValueError('violation decision identifies a stale or foreign violation')
    episode, lineage = doc.get('episode'), doc.get('lineage')
    if (not isinstance(episode, dict) or episode != {'generation': expected.get('generation'),
            'owner_epoch': expected.get('owner_epoch')} or not isinstance(lineage, dict)
            or lineage != {'digest': expected.get('lineage_digest')}):
        raise ValueError('violation decision lineage or generation changed')
    choice = doc.get('choice')
    if choice not in {'release_to_auto_v1', 'cancel'}:
        raise ValueError('unsupported violation decision choice')
    if (doc['question'] != expected.get('question') or doc['asked_by'] != expected.get('asked_by')
            or _pointer(doc, pointer) != doc['answer']
            or doc['answer'] != (expected.get('answer_by_choice') or {}).get(choice)):
        raise ValueError('violation decision differs from the recorded owner question')
    granted = doc.get('granted')
    if (not isinstance(granted, dict) or set(granted) != {'resolution', 'exclusions_digest'}
            or granted.get('resolution') != choice or granted.get('exclusions_digest') != exclusion_digest(exclusions)):
        raise ValueError('violation decision cannot authorize an excluded operation')
    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)
        elif isinstance(value, dict):
            for item in value.values():
                yield from strings(item)

    forbidden = []
    for entry in exclusions:
        if not isinstance(entry, dict):
            raise ValueError('denied-operation exclusion is invalid')
        forbidden.extend(value for value in strings(entry.get('operation_ref')) if len(value) >= 8)
        detail = entry.get('detail') or {}
        if not isinstance(detail, dict) or not isinstance(detail.get('paths', []), list):
            raise ValueError('denied-operation detail is invalid')
        forbidden.extend(value for value in detail.get('paths', []) if isinstance(value, str) and len(value) >= 8)
        forbidden.extend(value for value in (detail.get('path'), detail.get('move_path'))
                         if isinstance(value, str) and len(value) >= 8)
    fields = list(strings(doc))
    if any(value in field for value in forbidden for field in fields):
        raise ValueError('violation decision names an excluded operation')
    return {'choice': choice, 'source': {'path': str(path), 'sha256': digest, 'pointer': pointer},
            'violation_id': doc['violation_id'], 'exclusions_digest': exclusion_digest(exclusions)}


def _open_native_stream(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('native stream path must be absolute')
    directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise ValueError('native stream must be regular and owned by the execution user')
    return fd


def claude_cwd_inside_checkout(value, cwd):
    """True for the frozen cwd itself or a real directory below it in the same checkout.

    Claude records the shell's working directory on every transcript row, so a worker that runs
    `cd scripts` inside its frozen checkout moves its later rows to a subdirectory (2026-12-08).
    Only a normalized absolute path under the frozen cwd counts. Each level below the frozen cwd
    must exist as a real directory, not a symlink, and must not hold its own `.git`, which would
    mark another repository, worktree or submodule.
    """
    if value == cwd:
        return True
    if (not isinstance(value, str) or not isinstance(cwd, str) or not os.path.isabs(value)
            or not os.path.isabs(cwd) or os.path.normpath(value) != value or os.path.normpath(cwd) != cwd):
        return False
    relative = os.path.relpath(value, cwd)
    if relative == '.' or relative == '..' or relative.startswith('../') or os.path.isabs(relative):
        return False
    current = cwd
    for part in relative.split('/'):
        current = os.path.join(current, part)
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            return False
        if not stat.S_ISDIR(mode) or os.path.lexists(os.path.join(current, '.git')):
            return False
    return True


def claude_session_identity(config_home, cwd, session, first_prompt, started_at, *, resume=False):
    """Read the transcript selected by the frozen Claude session, not by a caller."""
    config = Path(config_home)
    if (not config.is_absolute() or os.path.normpath(str(config)) != str(config)
            or not isinstance(cwd, str) or not os.path.isabs(cwd) or os.path.normpath(cwd) != cwd
            or not isinstance(first_prompt, str) or not first_prompt):
        raise ValueError('invalid Claude session scope')
    try:
        if str(uuid.UUID(session)) != session or uuid.UUID(session).version != 4:
            raise ValueError('invalid Claude session UUID')
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError('invalid Claude session UUID') from error
    start = agy.timestamp(started_at)
    path = config / 'projects' / re.sub(r'[^A-Za-z0-9-]', '-', cwd) / (session + '.jsonl')
    fd = _open_native_stream(path)
    try:
        before = os.fstat(fd)
        digest = hashlib.sha256()
        first = None
        identified = False
        identified_cwd = False
        new_entry = False
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            while True:
                line = stream.readline(16 * 1024 * 1024 + 1)
                if not line:
                    break
                if len(line) > 16 * 1024 * 1024 or not line.endswith(b'\n'):
                    raise ValueError('Claude transcript record is oversized or incomplete')
                digest.update(line)
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeDecodeError) as error:
                    raise ValueError('invalid Claude transcript record') from error
                if not isinstance(row, dict) or row.get('sessionId') not in (None, session):
                    raise ValueError('Claude transcript session differs from frozen UUID')
                if row.get('cwd') is not None and not claude_cwd_inside_checkout(row.get('cwd'), cwd):
                    raise ValueError('Claude transcript cwd differs from frozen cwd')
                identified |= row.get('sessionId') == session
                identified_cwd |= row.get('cwd') == cwd
                if row.get('type') == 'user' and first is None and row.get('isMeta') is not True and row.get('isSidechain') is not True:
                    message = row.get('message')
                    content = message.get('content') if isinstance(message, dict) else None
                    if isinstance(content, str):
                        first = content
                    elif isinstance(content, list) and all(isinstance(part, dict) and part.get('type') in {'text', 'input_text'} and isinstance(part.get('text'), str) for part in content):
                        first = ''.join(part['text'] for part in content)
                    else:
                        raise ValueError('Claude first user prompt is not text')
                if row.get('timestamp') is not None and agy.timestamp(row['timestamp']) > start:
                    new_entry = True
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('Claude transcript changed during identification')
        if not identified or not identified_cwd or first != first_prompt or (resume and not new_entry):
            raise ValueError('Claude transcript does not prove the frozen session and turn')
        return {'path': str(path), 'native_root': str(config / 'projects'), 'session': session,
                'cwd': cwd, 'size': before.st_size, 'device': before.st_dev, 'inode': before.st_ino,
                'sha256': digest.hexdigest(), 'started_at': started_at}
    finally:
        os.close(fd)


def _birth_ns(fd):
    """Read Linux inode birth time on the already-open file, or fail closed."""
    class Timestamp(ctypes.Structure):
        _fields_ = [('sec', ctypes.c_int64), ('nsec', ctypes.c_uint32), ('reserved', ctypes.c_int32)]

    class Statx(ctypes.Structure):
        _fields_ = [('mask', ctypes.c_uint32), ('blksize', ctypes.c_uint32), ('attributes', ctypes.c_uint64),
                    ('nlink', ctypes.c_uint32), ('uid', ctypes.c_uint32), ('gid', ctypes.c_uint32),
                    ('mode', ctypes.c_uint16), ('spare0', ctypes.c_uint16), ('ino', ctypes.c_uint64),
                    ('size', ctypes.c_uint64), ('blocks', ctypes.c_uint64), ('attributes_mask', ctypes.c_uint64),
                    ('atime', Timestamp), ('btime', Timestamp), ('ctime', Timestamp), ('mtime', Timestamp),
                    ('rdev_major', ctypes.c_uint32), ('rdev_minor', ctypes.c_uint32),
                    ('dev_major', ctypes.c_uint32), ('dev_minor', ctypes.c_uint32),
                    ('spare', ctypes.c_uint64 * 14)]

    statx = getattr(ctypes.CDLL(None, use_errno=True), 'statx', None)
    if statx is None:
        raise ValueError('native filesystem birth time is unavailable')
    statx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Statx)]
    statx.restype = ctypes.c_int
    result = Statx()
    if statx(fd, b'', 0x1000, 0x800, ctypes.byref(result)) != 0 or not result.mask & 0x800:
        raise ValueError('native filesystem birth time is unavailable')
    if result.btime.sec < 0 or result.btime.nsec >= 1_000_000_000:
        raise ValueError('native filesystem birth time is invalid')
    return result.btime.sec * 1_000_000_000 + result.btime.nsec


def _time_ns(value):
    moment = agy.timestamp(value).astimezone(timezone.utc)
    delta = moment - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000


def codex_nonce_marker(nonce):
    return 'Attempt nonce: ' + nonce


def codex_nonce_suffix(nonce):
    """What a managed one-line Codex prompt ends with."""
    return ' | ' + codex_nonce_marker(nonce)


def codex_prompt_carries_nonce(prompt, nonce):
    """Accept the one-line suffix, and the marker on a line of its own as rollouts before it have."""
    lines = prompt.split('\n')
    if len(lines) == 1 and prompt.endswith(codex_nonce_suffix(nonce)):
        return True
    return codex_nonce_marker(nonce) in lines


def codex_session_identity(codex_home, cwd, first_prompt, nonce, started_at, deadline):
    """Find one cooperatively unique new rollout in the prepared Codex home."""
    home = Path(codex_home)
    if (not home.is_absolute() or os.path.normpath(str(home)) != str(home)
            or not isinstance(cwd, str) or not os.path.isabs(cwd) or os.path.normpath(cwd) != cwd
            or not isinstance(nonce, str) or not re.fullmatch(r'[a-f0-9]{16}', nonce)
            or not isinstance(first_prompt, str) or not codex_prompt_carries_nonce(first_prompt, nonce)):
        raise ValueError('invalid Codex session scope or nonce')
    lower, upper = _time_ns(started_at), _time_ns(deadline)
    if lower >= upper:
        raise ValueError('invalid Codex start and observation interval')
    native_root = home / 'sessions'
    if native_root.is_symlink() or not native_root.is_dir():
        raise ValueError('Codex sessions root is unavailable')
    matches = []
    def failed(error):
        raise error
    for current, directories, names in os.walk(native_root, followlinks=False, onerror=failed):
        if any((Path(current) / name).is_symlink() for name in directories):
            raise ValueError('Codex session discovery encountered a symlink')
        for name in names:
            match = re.fullmatch(r'rollout-.+-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl', name)
            if not match:
                continue
            path = Path(current) / name
            fd = _open_native_stream(path)
            try:
                before = os.fstat(fd)
                created = _birth_ns(fd)
                if not lower < created <= upper:
                    continue
                digest = hashlib.sha256()
                meta = None
                first = None
                with os.fdopen(fd, 'rb', closefd=False) as stream:
                    for number in range(1, 2**63):
                        line = stream.readline(16 * 1024 * 1024 + 1)
                        if not line:
                            break
                        if len(line) > 16 * 1024 * 1024 or not line.endswith(b'\n'):
                            raise ValueError('Codex rollout record is oversized or incomplete')
                        digest.update(line)
                        try:
                            row = json.loads(line)
                        except (ValueError, UnicodeDecodeError) as error:
                            raise ValueError('invalid Codex rollout record') from error
                        if not isinstance(row, dict):
                            raise ValueError('invalid Codex rollout record')
                        payload = row.get('payload')
                        if number == 1 and row.get('type') == 'session_meta':
                            meta = payload
                        item = payload.get('item') if isinstance(payload, dict) else None
                        if first is None and row.get('type') == 'event_msg' and isinstance(payload, dict) and payload.get('type') == 'item_completed' and isinstance(item, dict) and item.get('type') == 'UserMessage':
                            content = item.get('content')
                            if isinstance(content, str):
                                first = content
                            elif isinstance(content, list) and all(isinstance(part, dict) and part.get('type') in {'text', 'input_text'} and isinstance(part.get('text'), str) for part in content):
                                first = ''.join(part['text'] for part in content)
                            else:
                                first = ''
                after = os.fstat(fd)
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                    raise ValueError('Codex rollout changed during discovery')
                if isinstance(meta, dict) and meta.get('id') == match.group(1) and meta.get('cwd') == cwd and first == first_prompt:
                    matches.append({'path': str(path), 'native_root': str(native_root), 'session': match.group(1),
                                    'cwd': cwd, 'size': before.st_size, 'device': before.st_dev, 'inode': before.st_ino,
                                    'sha256': digest.hexdigest(), 'started_at': started_at, 'birth_ns': created,
                                    'evidence_class': 'cooperative uniqueness (nonce in frozen prompt); not a native process-to-session receipt',
                                    'residual': 'a same-user process could copy the prompt'})
            finally:
                os.close(fd)
    if len(matches) != 1:
        raise ValueError('Codex rollout discovery did not find exactly one match')
    return matches[0]


def codex_resume_identity(previous, cwd, original_prompt, turn_prompt, nonce, started_at):
    """Require the bound rollout's original prompt and a new resumed user turn."""
    if (not isinstance(previous, dict) or not isinstance(turn_prompt, str)
            or not isinstance(nonce, str) or not re.fullmatch(r'[a-f0-9]{16}', nonce)
            or not codex_prompt_carries_nonce(turn_prompt, nonce)):
        raise ValueError('Codex resume lacks its bound source or nonce')
    start = agy.timestamp(started_at)
    path = Path(previous.get('path') or '')
    native_root = Path(previous.get('native_root') or '')
    session = previous.get('session')
    if (not native_root.is_absolute() or not path.is_absolute() or not path.is_relative_to(native_root)
            or not isinstance(session, str) or not agy.UUID.fullmatch(session)
            or not path.name.endswith('-' + session + '.jsonl')):
        raise ValueError('Codex resumed source identity is invalid')
    fd = _open_native_stream(path)
    try:
        before = os.fstat(fd)
        if (before.st_dev, before.st_ino) != (previous.get('device'), previous.get('inode')):
            raise ValueError('Codex resumed source inode changed')
        digest = hashlib.sha256()
        first = None
        new_turn = False
        meta = None
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            for number in range(1, 2**63):
                line = stream.readline(16 * 1024 * 1024 + 1)
                if not line:
                    break
                if len(line) > 16 * 1024 * 1024 or not line.endswith(b'\n'):
                    raise ValueError('Codex resumed record is oversized or incomplete')
                digest.update(line)
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeDecodeError) as error:
                    raise ValueError('invalid Codex resumed record') from error
                if not isinstance(row, dict):
                    raise ValueError('invalid Codex resumed record')
                payload = row.get('payload')
                if number == 1 and row.get('type') == 'session_meta':
                    meta = payload
                item = payload.get('item') if isinstance(payload, dict) else None
                if (row.get('type') != 'event_msg' or not isinstance(payload, dict)
                        or payload.get('type') != 'item_completed' or not isinstance(item, dict)
                        or item.get('type') != 'UserMessage'):
                    continue
                content = item.get('content')
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list) and all(isinstance(part, dict) and part.get('type') in {'text', 'input_text'} and isinstance(part.get('text'), str) for part in content):
                    text = ''.join(part['text'] for part in content)
                else:
                    text = ''
                if first is None:
                    first = text
                if text == turn_prompt and row.get('timestamp') is not None and agy.timestamp(row['timestamp']) > start:
                    new_turn = True
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('Codex resumed source changed during discovery')
        if (not isinstance(meta, dict) or meta.get('id') != session or meta.get('cwd') != cwd
                or first != original_prompt or not new_turn):
            raise ValueError('Codex resumed transcript does not prove the original session and new turn')
        return {'path': str(path), 'native_root': str(native_root), 'session': session, 'cwd': cwd,
                'size': before.st_size, 'device': before.st_dev, 'inode': before.st_ino,
                'sha256': digest.hexdigest(), 'started_at': started_at,
                'evidence_class': 'cooperative uniqueness (nonce in frozen prompt); not a native process-to-session receipt',
                'residual': 'a same-user process could copy the prompt'}
    finally:
        os.close(fd)


def _claude_children(directory):
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError('Claude subagent root cannot be a symlink')
    if not directory.exists():
        return []
    if not directory.is_dir() or directory.stat().st_uid != os.getuid():
        raise ValueError('Claude subagent root is invalid or not owned by the execution user')
    files = []
    def failed(error):
        raise error
    for current, dirs, names in os.walk(directory, followlinks=False, onerror=failed):
        for name in dirs:
            child = Path(current) / name
            if child.is_symlink() or child.stat().st_uid != os.getuid():
                raise ValueError('Claude subagent directory must be owned and cannot be a symlink')
        for name in names:
            if name.endswith('.jsonl'):
                path = Path(current) / name
                if path.is_symlink():
                    raise ValueError('Claude subagent file cannot be a symlink')
                files.append(path)
    return sorted(files)


def scan_claude(main, session, cwd, since, *, settled, exclusions=None, decision_at=None):
    """Scan a bound Claude parent and recursive child manifest for policy events."""
    main = Path(main)
    if not agy.UUID.fullmatch(session) or main.name != session + '.jsonl':
        raise ValueError('Claude session path does not match native identity')
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or os.path.normpath(cwd) != cwd:
        raise ValueError('Claude execution cwd must be canonical')
    start = agy.timestamp(since)
    child_root = main.parent / session / 'subagents'
    children = _claude_children(child_root)
    manifest = []
    records = []
    links = []
    assistants = {}
    audit_rows = []
    quota_rows = []
    decision_at = int(time.time()) if decision_at is None else decision_at
    if type(decision_at) is not int:
        raise ValueError('Claude quota decision time must be an integer')
    identified = set()
    identified_cwd = set()
    for path in [main, *children]:
        fd = _open_native_stream(path)
        try:
            before = os.fstat(fd)
            digest = hashlib.sha256()
            child = path != main
            child_id = path.stem.removeprefix('agent-') if child and path.name.startswith('agent-') else None
            if child and not child_id:
                raise ValueError('Claude child filename lacks agent identity')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                number = 0
                while True:
                    line = stream.readline(16 * 1024 * 1024 + 1)
                    if not line:
                        break
                    number += 1
                    if len(line) > 16 * 1024 * 1024 or not line.endswith(b'\n'):
                        raise ValueError('Claude record is oversized or incomplete')
                    digest.update(line)
                    try:
                        row = json.loads(line)
                    except (ValueError, UnicodeDecodeError) as error:
                        raise ValueError('Claude record is malformed') from error
                    if not isinstance(row, dict):
                        raise ValueError('Claude record is not an object')
                    if row.get('sessionId') == session and (not child or row.get('agentId') == child_id):
                        identified.add(str(path))
                    if isinstance(row.get('cwd'), str) and os.path.isabs(row['cwd']) and os.path.normpath(row['cwd']) == row['cwd']:
                        identified_cwd.add(str(path))
                    if row.get('sessionId') not in (None, session):
                        raise ValueError('Claude record belongs to another session')
                    if child and (row.get('agentId') not in (None, child_id) or row.get('isSidechain') is False):
                        raise ValueError('Claude child identity differs from its path')
                    native_cwd = row.get('cwd')
                    if native_cwd is not None and native_cwd != cwd:
                        if ((not child and not claude_cwd_inside_checkout(native_cwd, cwd))
                                or not isinstance(native_cwd, str) or not os.path.isabs(native_cwd) or os.path.normpath(native_cwd) != native_cwd):
                            raise ValueError('Claude cwd is invalid for its native session')
                    origin = row.get('origin') or (row.get('attachment') or {}).get('origin') or {}
                    if isinstance(origin, dict) and isinstance(origin.get('senderTaskId'), str):
                        links.append((child_id, origin['senderTaskId']))
                    if row.get('type') == 'assistant' and isinstance(row.get('uuid'), str):
                        assistants[row['uuid']] = (row, {'path': str(path), 'line': number,
                                                         'sha256': hashlib.sha256(line).hexdigest()})
                    if row.get('type') == 'assistant' and row.get('isApiErrorMessage') is True:
                        quota_rows.append((row, path, number, hashlib.sha256(line).hexdigest(), child_id))
                    if exclusions is not None and row.get('type') == 'assistant':
                        audit_rows.append((row, {'path': str(path), 'line': number,
                                                'sha256': hashlib.sha256(line).hexdigest()}))
                    if row.get('type') == 'user':
                        if row.get('timestamp') is not None and agy.timestamp(row['timestamp']) < start:
                            continue
                        records.append((row, path, number, hashlib.sha256(line).hexdigest(), child_id))
            after = os.fstat(fd)
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError('Claude native source changed during scan')
            manifest.append({'path': str(path), 'size': before.st_size, 'device': before.st_dev, 'inode': before.st_ino,
                             'mtime_ns': before.st_mtime_ns, 'sha256': digest.hexdigest(), 'child_id': child_id})
        finally:
            os.close(fd)
    if _claude_children(child_root) != children:
        raise ValueError('Claude child membership changed during scan')
    for record in manifest:
        current = os.stat(record['path'], follow_symlinks=False)
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (record['device'], record['inode'], record['size'], record['mtime_ns']):
            raise ValueError('Claude manifest changed after scan')
    events = []
    parent_links = set()
    changed = True
    while changed:
        linked = {target for parent, target in links if parent is None or parent in parent_links}
        changed = not linked.issubset(parent_links)
        parent_links.update(linked)
    incomplete = (any(item['path'] not in identified or item['path'] not in identified_cwd for item in manifest)
                  or any(item['child_id'] not in parent_links for item in manifest if item['child_id'])
                  or bool(parent_links - {item['child_id'] for item in manifest if item['child_id']}))
    quota_observations = []
    for row, path, number, line_hash, child_id in quota_rows:
        signal = claude_quota(row, decision_at)
        if signal['status'] not in {'exhausted', 'adapter_block'}:
            continue
        native_cwd = row.get('cwd')
        if (row.get('sessionId') != session or not isinstance(native_cwd, str)
                or not os.path.isabs(native_cwd) or os.path.normpath(native_cwd) != native_cwd
                or (not child_id and not claude_cwd_inside_checkout(native_cwd, cwd)) or (child_id and child_id not in parent_links)):
            incomplete = True
            continue
        try:
            observed = agy.timestamp(row.get('timestamp'))
        except ValueError:
            incomplete = True
            continue
        if observed < start:
            continue
        if observed.timestamp() > decision_at:
            incomplete = True
            continue
        quota_observations.append({'signal': signal, 'source': {'path': str(path), 'line': number,
                                    'sha256': line_hash}, 'session': session, 'observed_at': row['timestamp']})
    for row, path, number, line_hash, child_id in records:
        classification = claude_policy(row)
        if classification in {'not_policy_event'}:
            continue
        if row.get('timestamp') is None:
            parent = assistants.get(row.get('sourceToolAssistantUUID'))
            try:
                if parent is None or parent[1]['path'] != str(path):
                    raise ValueError('missing same-source tool ancestry')
                parent_time = agy.timestamp(parent[0].get('timestamp'))
            except (TypeError, ValueError):
                incomplete = True
                continue
            if parent_time < start:
                continue
        source = {'path': str(path), 'line': number, 'sha256': line_hash}
        entry = {'classification': classification, 'source': source, 'child_id': child_id,
                 'operation': None, 'operation_status': 'unresolved'}
        linked = assistants.get(row.get('sourceToolAssistantUUID'))
        if linked and linked[1]['path'] != str(path):
            incomplete = True
            linked = None
        assistant, use_source = linked if linked else (None, None)
        message = (assistant or {}).get('message') or {}
        blocks = message.get('content') if isinstance(message, dict) else None
        content = (row.get('message') or {}).get('content') or []
        ids = {item['tool_use_id'] for item in content if isinstance(item, dict) and item.get('type') == 'tool_result'
               and isinstance(item.get('tool_use_id'), str) and item['tool_use_id']}
        uses = [item for item in (blocks if isinstance(blocks, list) else []) if isinstance(item, dict)
                and item.get('type') == 'tool_use' and item.get('id') in ids]
        if classification == 'policy_rejected' and len(uses) == 1:
            use = uses[0]
            tool_input = use.get('input') if isinstance(use.get('input'), dict) else {}
            if use.get('name') == 'Bash' and isinstance(tool_input.get('command'), str):
                entry['operation'] = {'category': 'command', 'operation_ref': use.get('id'),
                                      'source': use_source, 'detail': normalize_command(tool_input['command'], row.get('cwd') or cwd)}
                entry['operation']['digest'] = hashlib.sha256(json.dumps(entry['operation'], sort_keys=True).encode()).hexdigest()
                entry['operation_status'] = 'resolved'
            elif use.get('name') in {'Edit', 'Write'}:
                try:
                    detail = normalize_claude_file(use['name'], tool_input, row.get('cwd') or cwd)
                except ValueError:
                    pass
                else:
                    entry['operation'] = {'category': 'file', 'operation_ref': use.get('id'),
                                          'source': use_source, 'detail': detail}
                    entry['operation']['digest'] = hashlib.sha256(json.dumps(entry['operation'], sort_keys=True).encode()).hexdigest()
                    entry['operation_status'] = 'resolved'
        events.append(entry)
    coverage = 'coverage_pending' if not settled else 'coverage_unverified' if incomplete else coverage_for(
        'claude', started=True, manifest_complete=True, settled=True,
        events=[item['classification'] for item in events])
    result = {'coverage': coverage, 'manifest': manifest, 'events': events, 'session': session, 'cwd': cwd,
              'manifest_complete': not incomplete, 'settled': settled, 'quota_observations': quota_observations}
    if exclusions is not None:
        findings, audit_complete = [], bool(settled and not incomplete)
        for row, source in audit_rows:
            message = row.get('message')
            content = message.get('content') if isinstance(message, dict) else None
            if not isinstance(content, list):
                audit_complete = False
                continue
            tools = [block for block in content if isinstance(block, dict) and block.get('type') == 'tool_use']
            if not tools:
                continue
            try:
                timestamp = agy.timestamp(row.get('timestamp'))
            except (TypeError, ValueError):
                audit_complete = False
                continue
            if timestamp < start:
                continue
            for tool in tools:
                finding = audit_claude_tool(tool, exclusions, row.get('cwd') or cwd)
                findings.append({**finding, 'source': source})
        result.update(audit_findings=findings, audit_complete=audit_complete)
    return result


def native_policy_key(attempt, native_event):
    return hashlib.sha256(json.dumps({'attempt': attempt['number'], 'source': native_event['source'],
        'classification': native_event['classification']}, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def record_policy_event(task, attempt, native_event):
    """Record a new bound policy event once; historical released events do not re-hold."""
    if not isinstance(native_event, dict) or native_event.get('classification') not in {'policy_rejected', 'policy_unclassified'}:
        raise ValueError('only an evidenced policy event may create a hold')
    source = native_event.get('source')
    if (not isinstance(source, dict) or not isinstance(source.get('path'), str) or not os.path.isabs(source['path'])
            or not isinstance(source.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', source['sha256'])
            or type(source.get('line')) is not int or source['line'] < 1):
        raise ValueError('policy event source is invalid')
    key = native_policy_key(attempt, native_event)
    events = task.setdefault('policy_events', [])
    if any(event.get('native_event_key') == key for event in events):
        return False
    previous = task.get('policy_hold') or {}
    operation = native_event.get('operation')
    if operation is None:
        operation = {'category': 'unresolved', 'source': dict(source)}
        operation['digest'] = hashlib.sha256(json.dumps(operation, sort_keys=True).encode()).hexdigest()
    denied = task.setdefault('denied_operations', [])
    if operation not in denied:
        denied.append(operation)
    hold = {'state': 'active', 'source': 'native_policy', 'classification': native_event['classification'],
            'harness': attempt['kind'], 'task': task['id'], 'attempt': attempt['number'],
            'generation': max([previous.get('generation', 0)] + [item.get('generation', 0) for item in events]) + 1, 'native_event_key': key,
            'source_receipt': dict(source), 'operation_digest': operation.get('digest'),
            'origin': dict(task.get('origin') or {}), 'cwd': (attempt.get('execution_context') or {}).get('execution_cwd')}
    if not (previous.get('state') == 'active' and previous.get('source') == 'exclusion_violation'):
        task['policy_hold'] = hold
    events.append(dict(hold))
    task.pop('quota_selection', None)
    task['state'] = 'needs-user'
    if isinstance(task.get('quota_episode'), dict):
        task['quota_episode'].pop('owner_grant', None)
    return True


def native_policy_decision(path, digest, pointer, expected, exclusions, policy):
    """Validate one owner release for a native policy event without authorizing replay."""
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('policy decision digest is invalid')
    raw = agy.read_regular(path, limit=1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('policy decision digest changed')
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError('invalid policy decision JSON') from error
    allowed = {'kind', 'task', 'request', 'verified_by_front', 'question', 'answer', 'granted',
               'asked_by', 'at', 'episode', 'lineage', 'choice', 'native_event_key'}
    if not isinstance(doc, dict) or set(doc) != allowed or doc.get('kind') != 'owner decision via question tool':
        raise ValueError('policy release requires the recorded owner question')
    for field in ('task', 'request', 'verified_by_front', 'question', 'answer', 'asked_by', 'at', 'native_event_key'):
        if not isinstance(doc.get(field), str) or not doc[field].strip():
            raise ValueError('policy decision is missing ' + field)
    try:
        at = datetime.fromisoformat(doc['at'].replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError('invalid policy decision timestamp') from error
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('policy decision timestamp lacks timezone')
    choice = 'release_to_auto_v1' if policy == 'auto-v1' else 'release_to_legacy' if policy == 'legacy' else None
    if not choice or doc.get('choice') != choice:
        raise ValueError('policy release cannot change the task contract')
    if (doc['task'] != expected.get('task') or doc['request'] != expected.get('path')
            or doc['native_event_key'] != expected.get('native_event_key')
            or doc['question'] != expected.get('question') or doc['asked_by'] != expected.get('asked_by')
            or doc.get('episode') != {'generation': expected.get('generation'), 'owner_epoch': expected.get('owner_epoch')}
            or doc.get('lineage') != {'digest': expected.get('lineage_digest')}
            or _pointer(doc, pointer) != doc['answer']
            or doc['answer'] != (expected.get('answer_by_choice') or {}).get(choice)):
        raise ValueError('policy decision does not match the frozen question and hold')
    granted = doc.get('granted')
    if (not isinstance(granted, dict) or set(granted) != {'resolution', 'exclusions_digest'}
            or granted.get('resolution') != choice or granted.get('exclusions_digest') != exclusion_digest(exclusions)):
        raise ValueError('policy release must preserve all denied-operation exclusions')
    return {'choice': choice, 'source': {'path': str(path), 'sha256': digest, 'pointer': pointer},
            'native_event_key': doc['native_event_key'], 'exclusions_digest': exclusion_digest(exclusions)}


def executable_stat(path, *, deadline=None):
    """Inspect a real owned executable via stat without trusting a version directory name."""
    if deadline is not None and time.monotonic() >= deadline:
        raise ValueError('executable stat deadline exceeded')
    fd = _open_native_stream(path)
    try:
        before = os.fstat(fd)
        if not before.st_mode & 0o111:
            raise ValueError('prepared executable is not executable')
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('prepared executable changed while inspecting')
        current = os.stat(path, follow_symlinks=False)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns):
            raise ValueError('prepared executable path changed while inspecting')
        if deadline is not None and time.monotonic() >= deadline:
            raise ValueError('executable stat deadline exceeded')
        return agy.stat_identity(before)
    finally:
        os.close(fd)


def verify_codex_rpc_process(pid, executable, expected_stat, *, deadline=None):
    """The codex status RPC's process proof; refused on macOS until codex is live-verified there."""
    procid.require_linux('the codex status RPC process proof')
    return verify_native_process(pid, executable, expected_stat, deadline=deadline)


def verify_darwin_process(pid, executable, expected_stat, deadline):
    """macOS: bind a live process's running image (path, vnode, Mach-O UUID) and its start."""
    image = procid.running_image(pid)
    if image['path'] != str(Path(executable).resolve(strict=True)):
        raise ValueError('RPC process executable differs from the prepared binary')
    expected = os.stat(executable, follow_symlinks=False)
    if (image['device'], image['inode']) != (expected.st_dev, expected.st_ino):
        raise ValueError('RPC process executable inode changed')
    live = {key: image[key] for key in ('device', 'inode', 'size', 'mtime_ns')}
    if live != expected_stat or executable_stat(executable, deadline=deadline) != expected_stat:
        raise ValueError('RPC process executable stat changed')
    fd = _open_native_stream(executable)
    try:
        uuids = procid.image_uuids(fd)
    finally:
        os.close(fd)
    # An image without LC_UUID (the agy binary has an all-zero one) is bound by path, vnode and stat only.
    if uuids - {bytes(16)} and image['uuid'] not in uuids:
        raise ValueError('RPC process image UUID differs from the prepared binary')
    if not procid.is_live(pid, image['start']):
        raise ValueError('RPC process identity changed')
    return {'pid': pid, 'start_identity': image['start'], 'executable_stat': expected_stat}


def verify_native_process(pid, executable, expected_stat, *, deadline=None):
    """Bind a live native process to the actual native inode, stat and start identity (Linux /proc, macOS procid)."""
    if deadline is not None and time.monotonic() >= deadline:
        raise ValueError('RPC process proof deadline exceeded')
    if type(pid) is not int or pid <= 0:
        raise ValueError('invalid RPC process ID')
    if not agy.is_stat_identity(expected_stat):
        raise ValueError('RPC process executable stat is invalid')
    if procid.darwin():
        return verify_darwin_process(pid, executable, expected_stat, deadline)
    proc = Path('/proc') / str(pid)
    stat_data = (proc / 'stat').read_text()
    tail = stat_data.rsplit(') ', 1)
    if len(tail) != 2 or len(tail[1].split()) <= 19:
        raise ValueError('RPC process start identity unavailable')
    started = tail[1].split()[19]
    actual_path = os.readlink(proc / 'exe')
    if actual_path.endswith(' (deleted)') or actual_path != str(Path(executable).resolve(strict=True)):
        raise ValueError('RPC process executable differs from the prepared binary')
    fd = os.open(proc / 'exe', os.O_RDONLY)
    try:
        live = os.fstat(fd)
        expected = os.stat(executable, follow_symlinks=False)
        if (live.st_dev, live.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError('RPC process executable inode changed')
        if agy.stat_identity(live) != expected_stat or executable_stat(executable, deadline=deadline) != expected_stat:
            raise ValueError('RPC process executable stat changed')
    finally:
        os.close(fd)
    tail_after = (proc / 'stat').read_text().rsplit(') ', 1)
    if len(tail_after) != 2 or len(tail_after[1].split()) <= 19 or tail_after[1].split()[19] != started:
        raise ValueError('RPC process identity changed')
    return {'pid': pid, 'start_identity': started, 'executable_stat': expected_stat}


def main(argv=None):
    """Inspect input as a proposal; only tasks.py can register native evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('inventory', help='show the supported agy variants')
    probe = commands.add_parser('probe', help='classify a supplied native-shaped JSON record')
    probe.add_argument('--kind', required=True, choices=('claude', 'codex-rpc', 'codex-rollout', 'agy'))
    probe.add_argument('--input', type=Path, required=True)
    probe.add_argument('--now', type=int, required=True)
    selection = commands.add_parser('select', help='compute a non-authoritative selection proposal')
    selection.add_argument('--input', type=Path, required=True)
    selection.add_argument('--now', type=int, required=True)
    resolution = commands.add_parser('agy-model', help='show the agy cell alternative the ledger accepts for a saved catalog')
    resolution.add_argument('--work-type', required=True)
    resolution.add_argument('--stage')
    resolution.add_argument('--failed-check', action='store_true')
    resolution.add_argument('--catalog', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'inventory':
        result = {'agy': [{'model': model, 'effort': effort} for model, effort in agy.VARIANTS.items()]}
    elif args.command == 'agy-model':
        try:
            digest = hashlib.sha256(agy.read_regular(args.catalog, limit=1024 * 1024)).hexdigest()
            cell = agy_cell(args.work_type, stage=args.stage, failed_check=args.failed_check)
            resolved = resolve_agy_cell(cell, agy.catalog_variants(args.catalog, digest))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        result = {'authority': 'proposal_only', 'model': resolved['model'], 'effort': resolved['effort'],
                  'alternative_index': resolved['alternative_index'],
                  'alternatives': cell.get('alternatives', [{'model': cell['model'], 'effort': cell['effort']}]),
                  'catalog_sha256': digest}
    else:
        try:
            data = json.loads(agy.read_regular(args.input, limit=1024 * 1024))
            if args.command == 'probe':
                adapters = {'claude': claude_quota, 'codex-rpc': codex_rpc, 'codex-rollout': codex_rollout}
                result = adapters[args.kind](data, args.now) if args.kind != 'agy' else unknown('agy_no_exhaustion_adapter')
            else:
                if (not isinstance(data, dict) or not isinstance(data.get('candidates'), list)
                        or not data['candidates'] or any(item not in ('claude', 'codex', 'agy') for item in data['candidates'])
                        or len(set(data['candidates'])) != len(data['candidates'])
                        or not isinstance(data.get('signals'), dict)
                        or any(key not in data['candidates'] or not isinstance(value, dict)
                               for key, value in data['signals'].items())):
                    raise ValueError('selection proposal has invalid candidates or signals')
                result = select(data['candidates'], data['signals'], args.now)
            result = {'authority': 'proposal_only', 'result': result}
        except (OSError, ValueError, TypeError, UnicodeDecodeError) as error:
            parser.error(str(error))
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
