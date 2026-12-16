"""Manifest-driven generative discovery. Consumer names stay in adapter files."""
from __future__ import annotations

import re

from .uve_fractal_contracts import ContractError, contracts
from .uve_fractal_events import make_event
from .uve_triage_store import discovery_session_id, json_text, sha256, stable_id

_PLACEHOLDER = re.compile(r'\{([^{}]+)\}')


def _reason(budget, role):
    return budget['termination_reasons'][role]


def _resolve_source(config, source_ref):
    document_ref, _, field = source_ref.partition('#')
    if not document_ref or not field:
        raise ContractError('budget_source_ref_invalid')
    return config.document(document_ref)[field]


def budget_snapshot(config, bundle):
    policy = bundle['budget_policy']
    assigned = {}
    unassigned = []
    for name in policy['required_dimensions']:
        row = policy['dimensions'][name]
        if row.get('status') == 'unassigned' or 'source_ref' not in row:
            unassigned.append(name)
            continue
        assigned[name] = _resolve_source(config, row['source_ref'])
    return {'assigned': assigned, 'unassigned': unassigned}


def semantic_key(policy, record):
    fields = policy['semantic_key_fields']
    excluded = set(policy['excluded_from_semantic_key'])
    if set(fields) & excluded:
        raise ContractError('semantic_key_field_excluded')
    if any(field not in record for field in fields):
        return None
    return tuple(record[field] for field in fields)


def merge_evidence(policy, target, source):
    for field in policy['evidence_merge_fields']:
        combined = list(target.get(field) or [])
        for ref in source.get(field) or []:
            if ref not in combined:
                combined.append(ref)
        target[field] = combined
    return target


def dedupe_observations(policy, records):
    grouped = {}
    ordered = []
    reopened = []
    for record in records:
        trigger = record.get(policy['reopen_record_field'])
        key = semantic_key(policy, record)
        if trigger in policy['reopen_triggers']:
            reopened.append(record)
        if key is None:
            ordered.append(record)
            continue
        current = grouped.get(key)
        if current is None:
            current = dict(record)
            for field in policy['evidence_merge_fields']:
                current[field] = list(record.get(field) or [])
            grouped[key] = current
            ordered.append(current)
        else:
            merge_evidence(policy, current, record)
    for record in reopened:
        key = semantic_key(policy, record)
        if key is not None and key in grouped:
            merge_evidence(policy, grouped[key], record)
        ordered.append(dict(record))
    return ordered


def _codes(config, bundle, producer):
    binding_ref = producer.get('taxonomy_binding_ref')
    if binding_ref is None:
        raise ContractError('taxonomy_binding_missing')
    binding = bundle['taxonomy_bindings']['bindings'][binding_ref]
    document = config.document(binding['document_ref'])
    container = document[binding['container']]
    code_field = binding.get('code_field')
    if code_field:
        return {row[code_field] for row in container}
    return set(container)


def _template(policy, ref, values):
    text = policy['question_templates'][ref]
    required = set(_PLACEHOLDER.findall(text))
    missing = sorted(required - set(values))
    if missing:
        raise ContractError('question_placeholder_missing')
    for key in required:
        value = values[key]
        if not isinstance(value, str) or not value.strip():
            raise ContractError('question_placeholder_blank')
        text = text.replace('{' + key + '}', value)
    if _PLACEHOLDER.search(text):
        raise ContractError('question_placeholder_unreplaced')
    return text


def record_evidence(policy, record, node_field):
    source = policy['evidence_field_map'][node_field]
    value = record.get(source, [])
    if value is None:
        value = []
    if not isinstance(value, list):
        raise ContractError('evidence_refs_not_a_list')
    return list(value)


def _evidence_payload(policy, record):
    return {field: record_evidence(policy, record, field) for field in policy['evidence_field_map']}


def _event(config, producer_ref, project, session, kind, payload, at, key):
    return make_event(config, producer_ref, stable_id(session, key, kind), project, session, kind, payload, at)


def _taxonomy_rule(config, bundle, producer, policy, rule, record, project, session, at, events):
    code = record.get('diagnostic_code') or record.get('code') or record.get('rule_id')
    if not isinstance(code, str) or code in _codes(config, bundle, producer):
        return
    node = stable_id(session, rule['rule_id'], code, 'node')
    question = _template(policy, rule['question_template_ref'], {'code': code})
    evidence = _evidence_payload(policy, record)
    events.append(_event(config, producer['producer_ref'], project, session, 'node_created', {
        'node_id': node, 'parent_node_id': None, 'question': question,
        'discriminator_ref': code, **evidence,
    }, at, node))
    if 'hypothesis_created' in rule['creates']:
        hypothesis = stable_id(session, node, 'hypothesis')
        statement = record.get('statement') or question
        events.append(_event(config, producer['producer_ref'], project, session, 'hypothesis_created', {
            'hypothesis_id': hypothesis, 'node_id': node, 'statement': statement, 'criterion_ref': code,
        }, at, hypothesis))
    if 'candidate_generated' in rule['creates']:
        identity = stable_id(code, evidence[rule['evidence_requirement']])
        version = rule['candidate_kind']
        candidate = stable_id(project, producer['source_system_id'], rule['candidate_kind'], identity, version)
        events.append(_event(config, producer['producer_ref'], project, session, 'candidate_generated', {
            'generation_id': stable_id(session, candidate, 'generation'), 'candidate_id': candidate,
            'candidate_kind': rule['candidate_kind'], 'identity_hash': identity, 'identity_version': version,
            'attempt_id': stable_id(session, candidate, 'attempt'), 'candidate_origin': rule['candidate_origin'],
        }, at, candidate))


def _dependency_rule(config, producer, policy, rule, project, session, at, events):
    source_ref = producer.get('dependency_source_ref')
    if not isinstance(source_ref, str) or not source_ref:
        node = stable_id(session, rule['rule_id'], 'missing-dependency')
        events.append(_event(config, producer['producer_ref'], project, session, 'node_created', {
            'node_id': node, 'parent_node_id': None,
            'question': _template(policy, rule['missing_source_question_template_ref'], {}),
            'discriminator_ref': rule['discriminator_ref'],
        }, at, node))
        events.append(_event(config, producer['producer_ref'], project, session, 'node_transition', {
            'node_id': node, 'from_state': 'queued', 'to_state': 'blocked', 'reason_ref': rule['missing_source_reason'],
        }, at, node + ':blocked'))
        return
    document = config.document(source_ref)
    pairs = document[document['pairs_field']]
    previous = None
    for pair in pairs:
        node = stable_id(session, rule['rule_id'], pair['from'], pair['to'])
        events.append(_event(config, producer['producer_ref'], project, session, 'node_created', {
            'node_id': node, 'parent_node_id': previous,
            'question': _template(policy, rule['question_template_ref'], {'from_module': pair['from'], 'to_module': pair['to']}),
            'discriminator_ref': rule['discriminator_ref'], 'supporting_refs': [source_ref],
        }, at, node))
        if 'edge_created' in rule['creates'] and previous is not None:
            events.append(_event(config, producer['producer_ref'], project, session, 'edge_created', {
                'edge_id': stable_id(previous, node, 'depends_on'), 'from_node_id': previous, 'to_node_id': node,
                'edge_kind': 'depends_on',
            }, at, node + ':edge'))
        previous = node


def _transfer_rule(config, producer, policy, rule, record, project, session, at, events):
    linked = record.get(rule['linked_field']) or []
    if not linked:
        return
    dedupe = contracts(config)['deduplication_policy']
    local = semantic_key(dedupe, record)
    for other in linked:
        if semantic_key(dedupe, other) != local or local is None:
            continue
        node = stable_id(session, rule['rule_id'], local, 'transferred')
        question = _template(policy, rule['question_template_ref'], {})
        events.append(_event(config, producer['producer_ref'], project, session, 'node_created', {
            'node_id': node, 'parent_node_id': None, 'question': question,
            'discriminator_ref': rule['discriminator_ref'],
            **_evidence_payload(policy, other),
        }, at, node))
        hypothesis = stable_id(session, node, 'hypothesis')
        events.append(_event(config, producer['producer_ref'], project, session, 'hypothesis_created', {
            'hypothesis_id': hypothesis, 'node_id': node,
            'statement': other.get('statement') or question, 'criterion_ref': rule['discriminator_ref'],
        }, at, hypothesis))
        identity = stable_id(project, local)
        version = rule['candidate_kind']
        candidate = stable_id(project, producer['source_system_id'], rule['candidate_kind'], identity, version)
        events.append(_event(config, producer['producer_ref'], project, session, 'candidate_generated', {
            'generation_id': stable_id(session, candidate), 'candidate_id': candidate,
            'candidate_kind': rule['candidate_kind'], 'identity_hash': identity, 'identity_version': version,
            'attempt_id': stable_id(session, candidate, 'attempt'), 'candidate_origin': rule['candidate_origin'],
        }, at, candidate))


def _registered_generator(config, producer, generator, record, project, session, at, events):
    if record.get('generator_id') != generator['generator_id']:
        return []
    schema = generator['output_question_schema']
    for field in schema['required']:
        if not isinstance(record.get(field), str) or not record[field].strip():
            raise ContractError('generator_question_missing')
    node = stable_id(session, generator['generator_id'], record[schema['question_field']])
    created = []
    if 'node_created' in generator['event_types']:
        created.append(_event(config, producer['producer_ref'], project, session, 'node_created', {
            'node_id': node, 'parent_node_id': None,
            'question': record[schema['question_field']], 'discriminator_ref': record['discriminator_ref'],
            'question_type': schema['question_type'],
        }, at, node))
    if 'hypothesis_created' in generator['event_types']:
        hypothesis = stable_id(node, 'hypothesis')
        created.append(_event(config, producer['producer_ref'], project, session, 'hypothesis_created', {
            'hypothesis_id': hypothesis, 'node_id': node, 'statement': record[schema['question_field']],
            'criterion_ref': record['discriminator_ref'],
        }, at, hypothesis))
    events.extend(created)
    follow = dict(record)
    follow['code'] = schema['question_type']
    follow.pop('generator_id', None)
    return [follow]


def assess_termination(bundle, *, queue_empty, processed_complete, gaps, emergence_assigned):
    budget = bundle['budget_policy']
    reasons = []
    if 'policy_budget' in gaps:
        reasons.append(_reason(budget, 'policy_budget'))
    if budget_snapshot_unassigned(bundle):
        reasons.append(_reason(budget, 'budget_dimension_unassigned'))
    if not emergence_assigned:
        reasons.append(_reason(budget, 'emergence_unassigned'))
    if not queue_empty or not processed_complete:
        reasons.append(_reason(budget, 'work_queue_pending'))
    converged = not reasons
    return {
        'converged': converged,
        'termination_reason': _reason(budget, 'converged') if converged else reasons[0],
        'reason_refs': reasons,
        'work_queue_empty': queue_empty and processed_complete,
        'verification_receipts': {'approves_gate': budget['verification_approves_gate']},
        'security_audit': {'status': budget['audit_status_unassessed']},
    }


def budget_snapshot_unassigned(bundle):
    return any(bundle['budget_policy']['dimensions'][name].get('status') == 'unassigned'
               or 'source_ref' not in bundle['budget_policy']['dimensions'][name]
               for name in bundle['budget_policy']['required_dimensions'])


def discover(config, producer_ref, report, records, *, occurred_at, project_id, session_id=None):
    bundle = contracts(config)
    producer = bundle['emit_policy']['producers'][producer_ref]
    producer = {**producer, 'producer_ref': producer_ref}
    policy = bundle['generator_policy']
    if policy['activation_capability'] not in producer.get('capabilities', []):
        return [], [], None
    limit = bundle['ingest']['max_records_per_source']
    deduped = dedupe_observations(bundle['deduplication_policy'], list(records))
    queue = list(deduped)
    processed = set()
    events = []
    gaps = []
    if session_id is None:
        run_id = report.get('run_id') or occurred_at
        if not isinstance(run_id, str) or not run_id:
            raise ContractError('native_source_run_required')
        session_id = discovery_session_id(producer_ref, run_id, sha256(json_text(report).encode()))
    session = session_id
    selectors = {
        'code_absent_from_taxonomy': lambda rule, record: _taxonomy_rule(
            config, bundle, producer, policy, rule, record, project_id, session, occurred_at, events),
        'semantic_key_other_adapter': lambda rule, record: _transfer_rule(
            config, producer, policy, rule, record, project_id, session, occurred_at, events),
    }
    session_rules = [rule for rule in policy['rules'] if rule['scope'] == 'session']
    observation_rules = [rule for rule in policy['rules'] if rule['scope'] == 'observation']
    for rule in session_rules:
        if rule['observation_selector'] == 'dependency_without_hypothesis':
            _dependency_rule(config, producer, policy, rule, project_id, session, occurred_at, events)
        elif rule['observation_selector'] not in selectors and rule['observation_selector'] != 'dependency_without_hypothesis':
            raise ContractError('unknown_observation_selector')
    while queue:
        if len(events) >= limit:
            gaps.append('policy_budget')
            break
        record = queue.pop(0)
        identity = stable_id(record)
        if identity in processed:
            continue
        processed.add(identity)
        for rule in observation_rules:
            selector = rule['observation_selector']
            if selector not in selectors:
                raise ContractError('unknown_observation_selector')
            selectors[selector](rule, record)
        declared_generator = record.get('generator_id')
        known_generators = {generator['generator_id'] for generator in policy['generators']}
        if isinstance(declared_generator, str) and declared_generator and declared_generator not in known_generators:
            raise ContractError('unknown_generator_id')
        for generator in policy['generators']:
            follow = _registered_generator(config, producer, generator, record, project_id, session, occurred_at, events)
            for child in follow:
                if stable_id(child) not in processed:
                    queue.append(child)
    emergence_assigned = bool(bundle['summary_policy'].get('emergence_criteria'))
    termination = assess_termination(
        bundle, queue_empty=not queue, processed_complete=not queue, gaps=gaps,
        emergence_assigned=emergence_assigned)
    if 'policy_budget' in gaps:
        termination['converged'] = False
        termination['termination_reason'] = _reason(bundle['budget_policy'], 'policy_budget')
    return events, gaps, termination
