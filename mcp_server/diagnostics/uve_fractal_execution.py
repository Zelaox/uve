"""Manifest-owned repair loop. Triage diagnoses. This actor applies only granted writes."""
from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

from .uve_fractal_contracts import ContractError, contracts, validate_strategy_document
from .uve_fractal_universal import _codes, discover
from .uve_triage_store import json_text, sha256, stable_id


def _reason(policy, role):
    try:
        return policy['termination_reasons'][role]
    except KeyError as exc:
        raise ContractError('termination_reason_missing:' + role) from exc


def _covered(relative, patterns):
    path = PurePosixPath(relative)
    return any(path.full_match(pattern) for pattern in patterns)


def _relative(config, path):
    return path.resolve().relative_to(config.root.resolve()).as_posix()


def _budget_value(config, policy, ref_key, field_key):
    document = config.document(policy[ref_key])
    field = policy[field_key]
    if field not in document:
        raise ContractError('budget_source_ref_invalid')
    value = document[field]
    if not isinstance(value, int) or value < 1:
        raise ContractError('budget_source_ref_invalid')
    return value


def _pointer(document, pointer):
    current = document
    for part in pointer:
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _authority_globs(config, policy):
    spec = config.policy('fractal_discovery_ref')
    protected = list(policy['immutable_globs'])
    for ref in (spec['execution_loop_policy_ref'], spec['verification_ref'], spec['proof_ref'], policy['repair_authorization_contract_ref']):
        if ref not in protected:
            protected.append(ref)
    return protected


def _assert_authority(config, bundle):
    policy = bundle['execution_loop']
    if policy.get('verification_approves_gate') is not False or policy.get('audit_approves_gate') is not False:
        raise ContractError('loop_cannot_approve_gate')
    repair = config.document(policy['repair_authorization_contract_ref'])
    if repair.get('triage_may_execute_repair') is not False or repair.get('bundle_reducer_may_execute_repair') is not False:
        raise ContractError('triage_cannot_execute_repair')
    rag = bundle['summary_policy']['database_dispositions'][policy['rag_system_id']]
    if rag.get('write_schema') is not False:
        raise ContractError('rag_schema_write_forbidden')
    protected = _authority_globs(config, policy)
    for pattern in policy['writable_globs'] + policy['output_globs']:
        for path in config.root.glob(pattern):
            if path.is_file() and _covered(_relative(config, path), protected):
                raise ContractError('authority_grant_overlaps_immutable')
    declared = set(policy['observation_selectors'])
    if declared != set(_SELECTORS):
        raise ContractError('execution_selector_mismatch')
    for strategy in policy['strategies']:
        if strategy['observation_selector'] not in declared or strategy['operation_kind'] not in policy['operation_kinds']:
            raise ContractError('unknown_repair_strategy')


def _triage_record(config, bundle, record):
    policy = bundle['execution_loop']
    binding = bundle['taxonomy_bindings']['bindings'][policy['triage_binding_ref']]
    document = config.document(binding['document_ref'])
    container = document[binding['container']]
    code_field = binding.get('code_field')
    code = record.get('diagnostic_code') or record.get('code') or record.get('rule_id')
    classified = None
    if code_field and isinstance(code, str):
        for row in container:
            if row.get(code_field) == code:
                classified = row
                break
    return {
        'code': code,
        'classified': classified is not None,
        'disposition': policy['unregistered_disposition'] if classified is None else code_field,
        'repair_executed': False,
    }


def _parse_receipt(text):
    found = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            found.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return found


def _invoke_verification(config, policy):
    verification = config.document(config.policy('fractal_discovery_ref')['verification_ref'])
    if policy['verification_slice_id'] not in verification['slice_selectors']:
        raise ContractError('unknown_verification_slice')
    script = config.path(policy['verification_script_ref'])
    if not script.is_file():
        raise ContractError('verification_script_missing')
    completed = subprocess.run(
        [sys.executable, '-B', str(script), policy['verification_slice_id']],
        cwd=config.root,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=verification['timeout_seconds'],
        check=False,
    )
    objects = _parse_receipt((completed.stdout or '') + '\n' + (completed.stderr or ''))
    receipt = objects[-1] if objects else {}
    path_field = policy['receipt_stdout_path_field']
    raw_path = receipt.get(path_field)
    if isinstance(raw_path, str) and raw_path:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = config.root / raw_path
        resolved = candidate.resolve()
        if resolved.is_relative_to(config.root.resolve()) and resolved.is_file():
            loaded = json.loads(resolved.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                receipt = {'stdout': receipt, 'file': loaded}
    return {'returncode': completed.returncode, 'receipt': receipt}


def _decision(policy, receipt):
    if 'file' in receipt:
        return _pointer(receipt['file'], policy['receipt_file_decision_pointer'])
    return receipt.get(policy['receipt_stdout_decision_field'])


def _evaluator(policy, receipt):
    if 'file' in receipt:
        return _pointer(receipt['file'], policy['receipt_file_evaluator_pointer'])
    return receipt.get('gate_evaluator_ref')


def _accepted(config, policy, invoked):
    verification = config.document(config.policy('fractal_discovery_ref')['verification_ref'])
    proof = config.document(config.policy('fractal_discovery_ref')['proof_ref'])
    decision = _decision(policy, invoked['receipt'])
    evaluator = _evaluator(policy, invoked['receipt'])
    if decision not in policy['accepted_gate_decisions']:
        return False
    if evaluator not in proof['allowed_evaluator_refs']:
        return False
    if evaluator == verification['actor_ref']:
        return False
    return True


def _forbidden(policy, payload):
    if not isinstance(payload, dict):
        return False
    for rule in policy['forbidden_mutations']:
        if _pointer(payload, rule['pointer']) == rule['refused_value']:
            return True
    return False


def _grant(config, policy, relative, *, output=False):
    protected = _authority_globs(config, policy)
    if _covered(relative, protected):
        raise ContractError('authority_expansion_refused')
    allowed = policy['output_globs'] if output else policy['writable_globs']
    if not _covered(relative, allowed):
        raise ContractError('authority_expansion_refused')


def _read_json_bytes(payload):
    try:
        value = json.loads(payload.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _claim(strategy, record):
    claim = record.get(strategy['claim_field'])
    if not isinstance(claim, dict):
        raise ContractError('repair_claim_incomplete')
    for field in strategy['required_claim_fields']:
        if not isinstance(claim.get(field), str) or not claim[field]:
            raise ContractError('repair_claim_incomplete')
    return claim


def _apply_replacement(config, bundle, policy, strategy, record, intent):
    claim = _claim(strategy, record)
    target = config.path(claim['target_ref'])
    relative = claim['target_ref'].replace('\\', '/')
    _grant(config, policy, relative)
    before = target.read_bytes() if target.is_file() else None
    if before is None or sha256(before) != claim['before_sha256']:
        raise ContractError('repair_before_hash_mismatch')
    replacement = config.path(claim['replacement_ref']).read_bytes()
    limit = _budget_value(config, policy, 'evidence_budget_ref', 'byte_budget_field')
    if len(before) > limit or len(replacement) > limit:
        raise ContractError('policy_budget')
    if sha256(replacement) == claim['before_sha256']:
        raise ContractError('repair_candidate_unchanged')
    parsed = _read_json_bytes(replacement)
    if _forbidden(policy, parsed):
        raise ContractError('forbidden_mutation')
    entry = {'target_ref': relative, 'before': before, 'path': target, 'candidate_id': sha256(replacement), 'previous_candidate_id': claim['before_sha256'], 'strategy_id': strategy['strategy_id']}
    intent(entry)
    target.write_bytes(replacement)
    return entry


def _apply_deletion(config, bundle, policy, strategy, record, intent):
    claim = _claim(strategy, record)
    target = config.path(claim['target_ref'])
    relative = claim['target_ref'].replace('\\', '/')
    _grant(config, policy, relative)
    if not target.is_file():
        raise ContractError('repair_before_hash_mismatch')
    before = target.read_bytes()
    if sha256(before) != claim['before_sha256']:
        raise ContractError('repair_before_hash_mismatch')
    limit = _budget_value(config, policy, 'evidence_budget_ref', 'byte_budget_field')
    if len(before) > limit:
        raise ContractError('policy_budget')
    entry = {'target_ref': relative, 'before': before, 'path': target, 'candidate_id': stable_id(relative, strategy['operation_kind'], claim['before_sha256']), 'previous_candidate_id': claim['before_sha256'], 'strategy_id': strategy['strategy_id']}
    intent(entry)
    target.unlink()
    return entry


def _apply_scenario(config, bundle, policy, strategy, record, intent):
    producer_ref = record.get('producer_ref')
    producer = bundle['emit_policy']['producers'].get(producer_ref) if isinstance(producer_ref, str) else None
    if producer is None:
        raise ContractError('scenario_producer_missing')
    code = record.get('diagnostic_code') or record.get('code') or record.get('rule_id')
    if not isinstance(code, str) or code in _codes(config, bundle, producer):
        return None
    template = config.document(strategy['template_ref'])
    body = template['body']
    for name in strategy['template_placeholders']:
        if '{' + name + '}' not in body:
            raise ContractError('scenario_template_placeholder_missing')
    digest = sha256(code.encode('utf-8')).split(':', 1)[1]
    test_name = strategy['test_name_prefix'] + digest
    if not test_name.isidentifier():
        raise ContractError('scenario_test_name_invalid')
    binding = bundle['taxonomy_bindings']['bindings'][producer['taxonomy_binding_ref']]
    values = {
        'test_name': test_name,
        'anchor_literal': json.dumps(policy['scenario_anchor_ref']),
        'code_literal': json.dumps(code),
        'catalog_literal': json.dumps(binding['document_ref']),
        'container_literal': json.dumps(binding['container']),
    }
    rendered = body
    for name, value in values.items():
        rendered = rendered.replace('{' + name + '}', value)
    relative = strategy['output_dir_ref'].replace('\\', '/').rstrip('/') + '/' + test_name + '.py'
    _grant(config, policy, relative)
    target = config.path(relative)
    payload = rendered.encode('utf-8')
    if target.is_file() and sha256(target.read_bytes()) == sha256(payload):
        current = target.read_bytes()
        return {'target_ref': relative, 'before': current, 'path': target, 'candidate_id': sha256(payload), 'previous_candidate_id': sha256(payload), 'strategy_id': strategy['strategy_id'], 'already_recorded': True}
    before = target.read_bytes() if target.is_file() else None
    limit = _budget_value(config, policy, 'evidence_budget_ref', 'byte_budget_field')
    if len(payload) > limit or (before is not None and len(before) > limit):
        raise ContractError('policy_budget')
    entry = {'target_ref': relative, 'before': before, 'path': target, 'candidate_id': sha256(payload), 'previous_candidate_id': sha256(before) if before is not None else None, 'strategy_id': strategy['strategy_id']}
    intent(entry)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return entry


def _rollback(entry):
    path, before = entry['path'], entry['before']
    if before is None:
        if path.is_file():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(before)


def _encode_bytes(policy, payload):
    if policy['snapshot_byte_encoding'] != 'base64':
        raise ContractError('snapshot_encoding_unsupported')
    if payload is None:
        return None
    return base64.b64encode(payload).decode('ascii')


def _decode_bytes(policy, payload):
    if payload is None:
        return None
    if policy['snapshot_byte_encoding'] != 'base64':
        raise ContractError('snapshot_encoding_unsupported')
    return base64.b64decode(payload.encode('ascii'))


def _snapshot_path(config, policy):
    return _output(config, policy, policy['queue_snapshot_name'], None)


def _write_snapshot(config, policy, queue, processed, open_cycle):
    document = {
        'queue': queue,
        'processed': sorted(processed),
        'open_cycle': [{
            'target_ref': entry['target_ref'],
            'before_b64': _encode_bytes(policy, entry['before']),
        } for entry in open_cycle],
    }
    _snapshot_path(config, policy).write_text(json.dumps(document, ensure_ascii=False) + '\n', encoding='utf-8')


def _read_snapshot(config, policy):
    path = _snapshot_path(config, policy)
    if not path.is_file():
        raise ContractError('execution_snapshot_missing')
    document = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(document.get('queue'), list) or not isinstance(document.get('processed'), list) or not isinstance(document.get('open_cycle'), list):
        raise ContractError('execution_snapshot_invalid')
    return document


_OPERATIONS = {
    'evidence_bound_replacement': _apply_replacement,
    'evidence_bound_deletion': _apply_deletion,
    'verification_scenario': _apply_scenario,
}


def _dispatch(config, bundle, policy, strategy, record, intent):
    kind = strategy['operation_kind']
    handler = _OPERATIONS.get(kind)
    if handler is None or kind not in policy['operation_kinds']:
        raise ContractError('unknown_repair_strategy')
    return handler(config, bundle, policy, strategy, record, intent)


def _install_strategy(config, policy, proposal, intent):
    seen = {row['strategy_id'] for row in policy['strategies']}
    stage = _output(config, policy, policy['strategy_stage_name'], None)
    stage.write_text(json.dumps(proposal, ensure_ascii=False) + '\n', encoding='utf-8')
    try:
        isolated = json.loads(stage.read_text(encoding='utf-8'))
        validate_strategy_document(config, policy, isolated, seen)
        directory, _sep, leaf = policy['repair_strategy_glob'].rpartition('/')
        if not leaf.startswith('*'):
            raise ContractError('repair_strategy_glob_invalid')
        relative = directory + '/' + isolated['strategy_id'] + '.json'
        _grant(config, policy, relative)
        target = config.path(relative)
        payload = json.dumps(isolated, ensure_ascii=False).encode('utf-8')
        before = target.read_bytes() if target.is_file() else None
        entry = {'target_ref': relative, 'before': before, 'path': target, 'candidate_id': sha256(payload), 'previous_candidate_id': sha256(before) if before is not None else None, 'strategy_id': isolated['strategy_id']}
        intent(entry)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        policy['strategies'].append(isolated)
        return entry
    finally:
        if stage.is_file():
            stage.unlink()


def _operations(config, bundle, record):
    policy = bundle['execution_loop']
    operations = []
    for strategy in policy['strategies']:
        flag = strategy.get('requires_policy_flag')
        if flag and policy.get(flag) is not True:
            continue
        suppress = strategy.get('suppress_record_field')
        if suppress and record.get(suppress) is True:
            continue
        selector = _SELECTORS[strategy['observation_selector']]
        if not selector(record, strategy, config, bundle):
            continue
        operations.append(strategy)
    return operations


def _selector_claim(record, strategy, config, bundle):
    claim = record.get(strategy['claim_field'])
    return isinstance(claim, dict) and all(field in claim for field in strategy['required_claim_fields'])


def _selector_unregistered(record, strategy, config, bundle):
    code = record.get('diagnostic_code') or record.get('code') or record.get('rule_id')
    producer = bundle['emit_policy']['producers'].get(record.get('producer_ref'))
    if not isinstance(code, str) or not code or not producer or not producer.get('taxonomy_binding_ref'):
        return False
    return code not in _codes(config, bundle, producer)


_SELECTORS = {
    'repair_claim_present': _selector_claim,
    'unregistered_code': _selector_unregistered,
}


def _output(config, policy, name, payload):
    root = config.document(policy['report_output_root_ref'])['relative_path']
    relative = root.replace('\\', '/').rstrip('/') + '/' + name
    _grant(config, policy, relative, output=True)
    path = config.path(relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _memory(config, bundle, entry):
    policy = bundle['execution_loop']
    rag = bundle['summary_policy']['database_dispositions'][policy['rag_system_id']]
    entry['rag'] = {'system_id': policy['rag_system_id'], 'role': rag['role'], 'write_schema': rag['write_schema']}
    path = _output(config, policy, policy['journal_name'], entry)
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json_text(entry) + '\n')


def _restore_open_cycle(config, policy, open_cycle):
    for row in reversed(open_cycle):
        _rollback({'path': config.path(row['target_ref']), 'before': _decode_bytes(policy, row.get('before_b64'))})


def run_execution_loop(config, producer_ref, report, records, *, occurred_at, project_id):
    bundle = contracts(config)
    policy = bundle['execution_loop']
    _assert_authority(config, bundle)
    if set(policy['operation_kinds']) != set(_OPERATIONS):
        raise ContractError('execution_operation_mismatch')
    historical_field = policy['historical_evidence_field']
    historical = list(report.get(historical_field) or [])
    if report.get(policy['resume_field']) is True:
        snapshot = _read_snapshot(config, policy)
        _restore_open_cycle(config, policy, snapshot['open_cycle'])
        queue = [dict(row) for row in snapshot['queue']]
        processed = set(snapshot['processed'])
    else:
        queue = [dict(row) for row in records]
        processed = set()
    for row in queue:
        row.setdefault('producer_ref', producer_ref)
    applied = []
    refused = []
    triage = [_triage_record(config, bundle, row) for row in queue]
    if any(row['repair_executed'] for row in triage):
        raise ContractError('triage_cannot_execute_repair')
    pre_uve = _invoke_verification(config, policy)
    events, gaps, discovery_termination = discover(
        config, producer_ref, report, records, occurred_at=occurred_at, project_id=project_id)
    cycle_budget = _budget_value(config, policy, 'evidence_budget_ref', 'cycle_budget_field')
    cycles = 0
    termination = _reason(policy, 'no_actionable_finding')
    post_uve = None
    open_cycle = []

    def intent(entry):
        open_cycle.append(entry)
        _write_snapshot(config, policy, [record, *queue], processed, open_cycle)

    while queue:
        if cycles >= cycle_budget:
            termination = _reason(policy, 'policy_budget')
            _write_snapshot(config, policy, queue, processed, [])
            break
        record = queue.pop(0)
        identity = stable_id(record)
        if identity in processed:
            continue
        operations = _operations(config, bundle, record)
        proposal = record.get(policy['strategy_proposal_field'])
        if not operations and isinstance(proposal, dict):
            operations = [{'operation_kind': policy['strategy_proposal_field'], 'strategy_id': policy['strategy_proposal_field'], 'suppress_record_field': policy['strategy_installed_field']}]
        if not operations:
            processed.add(identity)
            _write_snapshot(config, policy, queue, processed, [])
            continue
        cycles += 1
        open_cycle = []
        _write_snapshot(config, policy, [record, *queue], processed, [])
        follow = []
        try:
            for strategy in operations:
                if strategy['operation_kind'] == policy['strategy_proposal_field']:
                    change = _install_strategy(config, policy, proposal, intent)
                else:
                    change = _dispatch(config, bundle, policy, strategy, record, intent)
                if change is None:
                    continue
                if not change.get('already_recorded'):
                    consequence = dict(record)
                    consequence.pop(policy['strategy_proposal_field'], None)
                    consequence[strategy.get('suppress_record_field') or policy['strategy_installed_field']] = True
                    consequence['candidate_id'] = change['candidate_id']
                    claim_field = strategy.get('claim_field')
                    if claim_field:
                        consequence.pop(claim_field, None)
                    follow.append(consequence)
        except ContractError as exc:
            for entry in reversed(open_cycle):
                _rollback(entry)
            open_cycle = []
            processed.add(identity)
            _write_snapshot(config, policy, queue, processed, [])
            refused.append({'reason': str(exc), 'record': identity})
            if str(exc) == 'policy_budget':
                termination = _reason(policy, 'policy_budget')
                break
            continue
        if not open_cycle:
            processed.add(identity)
            _write_snapshot(config, policy, queue, processed, [])
            continue
        post_uve = _invoke_verification(config, policy)
        if not _accepted(config, policy, post_uve):
            for entry in reversed(open_cycle):
                _rollback(entry)
            open_cycle = []
            processed.add(identity)
            _write_snapshot(config, policy, queue, processed, [])
            termination = _reason(policy, 'verification_not_accepted')
            break
        for entry in open_cycle:
            stored = {key: value for key, value in entry.items() if key not in {'path', 'before'}}
            applied.append(stored)
            _memory(config, bundle, {'occurred_at': occurred_at, 'change': stored, 'historical_evidence_refs': historical})
        processed.add(identity)
        for consequence in follow:
            if stable_id(consequence) not in processed:
                queue.append(consequence)
        open_cycle = []
        _write_snapshot(config, policy, queue, processed, [])
        termination = _reason(policy, 'repairs_verified')
    if post_uve is None:
        post_uve = _invoke_verification(config, policy)
        if applied and not _accepted(config, policy, post_uve):
            termination = _reason(policy, 'verification_not_accepted')
    audit = {
        'status': policy['audit_status_unassessed'],
        'approves_gate': policy['audit_approves_gate'],
        'new_candidate_ids': [row['candidate_id'] for row in applied],
        'refused': refused,
    }
    plan = {
        'occurred_at': occurred_at,
        'project_id': project_id,
        'producer_ref': producer_ref,
        'historical_observations': historical,
        'triage': triage,
        'discovery_event_count': len(events),
        'discovery_gaps': gaps,
        'discovery_termination': discovery_termination,
        'applied': applied,
        'refused': refused,
        'verification_receipts': {
            'approves_gate': policy['verification_approves_gate'],
            'pre_accepted': _accepted(config, policy, pre_uve),
            'post_accepted': _accepted(config, policy, post_uve),
        },
        'security_audit': audit,
        'termination_reason': termination,
        'converged': False,
    }
    _output(config, policy, policy['plan_name'], plan).write_text(json.dumps(plan, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return plan
