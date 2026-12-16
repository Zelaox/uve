"""Resolve and validate the manifest-owned semantic discovery contract."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from .uve_triage_store import json_text, sha256


class ContractError(ValueError):
    """The source/configuration cannot establish a semantic event."""


def instant(value):
    if not isinstance(value, str):
        raise ContractError('timestamp_required')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ContractError('invalid_timestamp') from exc
    if parsed.tzinfo is None:
        raise ContractError('timezone_required')
    return parsed.astimezone(timezone.utc).isoformat()


def _load_json_glob(config, pattern):
    paths = sorted(config.root.glob(pattern))
    if not paths:
        raise ContractError('manifest_glob_empty:' + pattern)
    loaded = []
    for path in paths:
        if not path.is_file():
            continue
        body = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(body, dict):
            raise ContractError('manifest_object_required')
        loaded.append(body)
    if not loaded:
        raise ContractError('manifest_glob_empty:' + pattern)
    return loaded


def _merge_adapters(config, spec, policy, lifecycle):
    registry = config.document(spec['adapter_registry_ref'])
    if registry.get('schema_version') != 'uve_fractal_discovery_adapter_registry.v1':
        raise ContractError('unknown_adapter_registry')
    adapters = {}
    for body in _load_json_glob(config, registry['adapter_manifest_glob']):
        ref = body.get('producer_ref')
        if not isinstance(ref, str) or not ref or ref in adapters:
            raise ContractError('duplicate_or_missing_producer_ref')
        origin = body.get('candidate_origin')
        origins = body.get('candidate_origins')
        allowed = set(lifecycle['candidate_origins'])
        if origin not in allowed or not isinstance(origins, list) or not set(origins) <= allowed:
            raise ContractError('unknown_candidate_origin')
        for source in body.get('evidence_source_refs') or []:
            pass
        adapters[ref] = body
    if not adapters:
        raise ContractError('adapter_registry_empty')
    for ref, adapter in adapters.items():
        current = policy['producers'].get(ref)
        if current is None:
            policy['producers'][ref] = adapter
            continue
        if adapter.get('source_system_id') != current.get('source_system_id'):
            raise ContractError('adapter_source_mismatch')
        for key, value in adapter.items():
            if key not in current:
                current[key] = value
    return registry, adapters


def _load_generators(config, spec, policy):
    document = config.document(spec['generator_policy_ref'])
    if document.get('schema_version') != 'uve_fractal_discovery_generator_policy.v1':
        raise ContractError('unknown_generator_policy')
    templates = document['question_templates']
    event_types = set(policy['event_fields'])
    field_map = document.get('evidence_field_map')
    if not isinstance(field_map, dict) or not field_map:
        raise ContractError('evidence_field_map_missing')
    for node_field, source_field in field_map.items():
        if not isinstance(node_field, str) or not node_field or not isinstance(source_field, str) or not source_field:
            raise ContractError('evidence_field_map_invalid')
    for rule in document['rules']:
        if rule['question_template_ref'] not in templates:
            raise ContractError('unknown_question_template')
        requirement = rule.get('evidence_requirement')
        if requirement is not None and requirement not in field_map:
            raise ContractError('evidence_requirement_unmapped')
        missing_template = rule.get('missing_source_question_template_ref')
        if rule['observation_selector'] == 'dependency_without_hypothesis':
            if missing_template not in templates:
                raise ContractError('unknown_question_template')
            if '{' in templates[missing_template] or '}' in templates[missing_template]:
                raise ContractError('missing_source_template_has_placeholders')
        elif missing_template is not None:
            raise ContractError('missing_source_template_unexpected')
        if not set(rule['creates']) <= event_types:
            raise ContractError('unknown_generator_event')
        if 'candidate_kind' in rule and rule['candidate_kind'] not in spec.get('_kinds', set()):
            pass
    generators = []
    seen = set()
    for body in _load_json_glob(config, document['hypothesis_generator_manifest_glob']):
        generator_id = body.get('generator_id')
        schema = body.get('output_question_schema') or {}
        if not generator_id or generator_id in seen or not schema.get('question_type') or not schema.get('question_field'):
            raise ContractError('invalid_hypothesis_generator')
        if not set(body.get('event_types') or []) <= event_types:
            raise ContractError('unknown_generator_event')
        seen.add(generator_id)
        generators.append(body)
    document['generators'] = generators
    return document


def validate_strategy_document(config, policy, body, seen):
    if body.get('schema_version') != policy['strategy_schema_version']:
        raise ContractError('unknown_repair_strategy')
    for key in policy['strategy_proposal_forbidden_keys']:
        if key in body:
            raise ContractError('authority_expansion_refused')
    strategy_id = body.get('strategy_id')
    if not isinstance(strategy_id, str) or not strategy_id.isidentifier() or strategy_id in seen:
        raise ContractError('duplicate_or_missing_strategy_id')
    if body.get('observation_selector') not in policy['observation_selectors']:
        raise ContractError('unknown_repair_strategy')
    if body.get('operation_kind') not in policy['operation_kinds']:
        raise ContractError('unknown_repair_strategy')
    if body.get('template_ref'):
        template = config.document(body['template_ref'])
        for name in body.get('template_placeholders') or []:
            if '{' + name + '}' not in template.get('body', ''):
                raise ContractError('scenario_template_placeholder_missing')
    elif not isinstance(body.get('claim_field'), str) or not body.get('required_claim_fields'):
        raise ContractError('repair_claim_incomplete')
    return body


def _load_execution_loop(config, spec):
    if 'execution_loop_policy_ref' not in spec:
        raise ContractError('execution_loop_policy_missing')
    policy = config.document(spec['execution_loop_policy_ref'])
    if policy.get('schema_version') != 'uve_fractal_discovery_execution_loop.v1':
        raise ContractError('unknown_execution_loop_policy')
    if policy.get('verification_approves_gate') is not False or policy.get('audit_approves_gate') is not False:
        raise ContractError('loop_cannot_approve_gate')
    repair = config.document(policy['repair_authorization_contract_ref'])
    if repair.get('triage_may_execute_repair') is not False or repair.get('bundle_reducer_may_execute_repair') is not False:
        raise ContractError('triage_cannot_execute_repair')
    if not policy.get('accepted_gate_decisions') or not policy.get('observation_selectors') or not policy.get('operation_kinds'):
        raise ContractError('execution_loop_contract_incomplete')
    if not policy.get('strategy_schema_version') or not policy.get('queue_snapshot_name') or not policy.get('strategy_proposal_field'):
        raise ContractError('execution_loop_contract_incomplete')
    strategies = []
    seen = set()
    for body in _load_json_glob(config, policy['repair_strategy_glob']):
        validate_strategy_document(config, policy, body, seen)
        seen.add(body['strategy_id'])
        strategies.append(body)
    if not strategies:
        raise ContractError('repair_strategy_registry_empty')
    policy['strategies'] = strategies
    return policy


def contracts(config):
    spec = config.policy('fractal_discovery_ref')
    if spec['schema_version'] != 'uve_fractal_discovery_telemetry.v1' or spec['enabled'] is not True:
        raise ContractError('discovery_contract_disabled_or_unknown')
    result = {'manifest': spec}
    for key in ('emit_policy', 'lifecycle', 'metrics', 'summary_policy', 'project_registry', 'database_catalog', 'ingest', 'proof'):
        result[key] = config.document(spec[key + '_ref'])
    policy = result['emit_policy']
    if policy['envelope_schema'] != 'uve_fractal_event.v1':
        raise ContractError('unsupported_envelope_schema')
    if not policy['idempotency_fields'] or len(set(policy['idempotency_fields'])) != len(policy['idempotency_fields']):
        raise ContractError('invalid_idempotency_contract')
    if not isinstance(policy.get('advisor_producer_ref'), str) or policy['advisor_producer_ref'] not in policy['producers']:
        raise ContractError('advisor_producer_ref_missing')
    registry, adapters = _merge_adapters(config, spec, policy, result['lifecycle'])
    result['adapter_registry'] = registry
    result['adapters'] = adapters
    kinds = set(result['lifecycle']['candidate_kinds'])
    spec_for_rules = {**spec, '_kinds': kinds}
    result['generator_policy'] = _load_generators(config, spec_for_rules, policy)
    for rule in result['generator_policy']['rules']:
        if rule.get('candidate_kind') not in kinds and 'candidate_kind' in rule:
            raise ContractError('unknown_candidate_kind')
        if rule.get('candidate_origin') not in set(result['lifecycle']['candidate_origins']):
            raise ContractError('unknown_candidate_origin')
    result['deduplication_policy'] = config.document(spec['deduplication_policy_ref'])
    result['budget_policy'] = config.document(spec['budget_policy_ref'])
    result['taxonomy_bindings'] = config.document(spec['taxonomy_bindings_ref'])
    result['execution_loop'] = _load_execution_loop(config, spec)
    dedupe = result['deduplication_policy']
    if set(dedupe['semantic_key_fields']) & set(dedupe['excluded_from_semantic_key']):
        raise ContractError('semantic_key_field_excluded')
    reasons = result['budget_policy']['termination_reasons']
    for role in ('converged', 'policy_budget', 'budget_dimension_unassigned', 'emergence_unassigned', 'work_queue_pending'):
        if role not in reasons:
            raise ContractError('termination_reason_missing:' + role)
    dimensions = result['budget_policy']['dimensions']
    if set(result['budget_policy']['required_dimensions']) != set(dimensions):
        raise ContractError('budget_dimension_mismatch')
    known_sources = {row['system_id'] for row in result['database_catalog']['systems']}
    for adapter in adapters.values():
        for source in adapter.get('evidence_source_refs') or []:
            if source not in known_sources:
                raise ContractError('unknown_evidence_source')
        binding = adapter.get('taxonomy_binding_ref')
        if binding is not None and binding not in result['taxonomy_bindings']['bindings']:
            raise ContractError('unknown_taxonomy_binding')
    for name, producer in policy['producers'].items():
        if not name or not producer['source_system_id'] or not set(producer['event_types']) <= set(policy['event_fields']):
            raise ContractError('unknown_producer_capability')
        if 'project_binding_ref' in producer:
            config.document(producer['project_binding_ref'])['project_id']
        if not producer['supported_versions'] or any(not isinstance(value,str) or not value for value in producer['supported_versions']):
            raise ContractError('invalid_producer_version_contract')
    for kind in ('node', 'hypothesis'):
        lifecycle = result['lifecycle'][kind]
        states = set(lifecycle['transitions'])
        if lifecycle['initial'] not in states or any(not set(items) <= states for items in lifecycle['transitions'].values()):
            raise ContractError('invalid_lifecycle_catalog')
    metrics = result['metrics']['definitions']
    if [row['ordinal'] for row in metrics] != list(range(1, len(metrics) + 1)):
        raise ContractError('invalid_metric_order')
    for key in ('metric_id', 'view_ref'):
        if len({row[key] for row in metrics}) != len(metrics):
            raise ContractError('duplicate_metric_definition')
    systems = {row['system_id'] for row in result['database_catalog']['systems']}
    if systems != set(result['summary_policy']['database_dispositions']):
        raise ContractError('database_disposition_incomplete')
    result['contract_sha256'] = sha256(json_text(result).encode())
    return result


def producer_project(config, bundle, producer_ref, project):
    try:
        producer = bundle['emit_policy']['producers'][producer_ref]
    except KeyError as exc:
        raise ContractError('unknown_producer') from exc
    if 'project_binding_ref' in producer and project != config.document(producer['project_binding_ref'])['project_id']:
        raise ContractError('producer_project_mismatch')
    if producer.get('project_registry_bound') and project not in {row['project_id'] for row in bundle['project_registry']['projects']}:
        raise ContractError('unregistered_project')
    return producer


def validate_event(config, bundle, event, *, native_project=None):
    from .uve_triage_store import stable_id

    policy = bundle['emit_policy']
    if not isinstance(event, dict) or set(policy['required_fields']) - event.keys():
        raise ContractError('incomplete_envelope')
    for key in policy['required_fields']:
        if key != 'payload' and (not isinstance(event[key], str) or not event[key].strip()):
            raise ContractError('invalid_envelope_field:' + key)
    if event['schema_version'] != policy['envelope_schema']:
        raise ContractError('unsupported_event_schema')
    producer = producer_project(config, bundle, event['producer_ref'], event['project_id'])
    if event['producer_version'] not in producer['supported_versions']:
        raise ContractError('unknown_producer_version')
    if producer.get('native_project_bound') and event['project_id'] != native_project:
        raise ContractError('native_project_binding_missing_or_mismatched')
    if event['event_type'] not in producer['event_types'] or event['source_system_id'] != producer['source_system_id']:
        raise ContractError('producer_event_or_source_mismatch')
    if event['maturity'] not in bundle['lifecycle']['maturities']:
        raise ContractError('unknown_maturity')
    instant(event['occurred_at'])
    if event['event_id'] != stable_id(*[event[key] for key in policy['idempotency_fields']]):
        raise ContractError('event_identity_mismatch')
    payload = event['payload']
    if not isinstance(payload, dict) or set(policy['event_fields'][event['event_type']]) - payload.keys():
        raise ContractError('missing_semantic_payload')
    if event['event_type'] == 'candidate_generated' and payload.get('candidate_origin') not in bundle['lifecycle']['candidate_origins']:
        raise ContractError('unknown_candidate_origin')
    return producer
