"""Native producer adapters; historical records are never silently reinterpreted."""
from __future__ import annotations

import json

from .uve_fractal_contracts import ContractError, contracts, instant, producer_project
from .uve_fractal_events import make_event
from .uve_triage_store import discovery_session_id, json_text, sha256, stable_id


def triage_events(config,producer_ref,report,*,source_run_id,occurred_at,project_id,records,subject_hash=None,environment=None):
    bundle=contracts(config); producer=producer_project(config,bundle,producer_ref,project_id)
    if not isinstance(source_run_id,str) or not source_run_id:
        raise ContractError('native_source_run_required')
    at=instant(occurred_at)
    subject_hash=sha256(json_text(report).encode()) if subject_hash is None else subject_hash
    session=discovery_session_id(producer_ref,source_run_id,subject_hash)
    def event(key,kind,payload):
        return make_event(config,producer_ref,stable_id(session,key),project_id,session,kind,payload,at)
    result=[event('session','session_opened',{'session_id':session,'subject_hash':subject_hash,
        'config_hash':sha256(json_text(config.spec).encode()),'policy_hash':bundle['contract_sha256'],
        'environment':producer['diagnostic_environment'] if environment is None else environment,'expected_producers':[producer_ref],
        'identity_scope':'original_subject' if environment is not None else 'diagnostic_report_bytes'})]
    root=stable_id(session,'root-question')
    result.append(event(root,'node_created',{'node_id':root,'parent_node_id':None,'question':producer['root_question'],
        'discriminator_ref':producer['root_discriminator_ref']}))
    gaps=[]; seen=set()
    if producer.get('coverage_field') and not report.get(producer['coverage_field']):
        gaps.append('producer_coverage_incomplete')
    children_field=producer.get('children_field')
    budget=config.policy('ingest_ref')['max_records_per_source']
    from .uve_fractal_universal import record_evidence
    evidence_fields=bundle['generator_policy']['evidence_field_map']
    pending=[(root,record) for record in reversed(records)]
    while pending:
        if len(result) + 2 >= budget:
            gaps.append('policy_budget')
            break
        parent,record=pending.pop()
        if isinstance(record,str):
            record={'code':record,'detail':record}
        if not isinstance(record,dict):
            gaps.append('unstructured_diagnostic_record'); continue
        code=record.get('diagnostic_code') or record.get('code') or record.get('rule_id')
        if not isinstance(code,str) or not code:
            gaps.append('diagnostic_rule_identity_missing'); continue
        identity=stable_id(parent,record) if children_field else stable_id(record)
        if identity in seen:
            continue
        seen.add(identity)
        node=stable_id(session,identity,'question')
        evidence={field: record_evidence(bundle['generator_policy'], record, field) for field in evidence_fields}
        result.append(event(node,'node_created',{'node_id':node,'parent_node_id':parent,
            'question':record.get('question') or producer['finding_question_template'].format(code=code),
            'discriminator_ref':record.get('rule_id') or code,'next_check_ref':record.get('next_check_ref') or code,
            **evidence}))
        if record.get('certainty')=='hypothesis':
            hypothesis=stable_id(session,identity,'hypothesis')
            result.append(event(hypothesis,'hypothesis_created',{'hypothesis_id':hypothesis,'node_id':node,
                'statement':record.get('statement') or record.get('description') or record.get('detail') or producer['hypothesis_template'].format(code=code),
                'criterion_ref':record.get('criterion_ref') or code}))
        if children_field:
            pending.extend((node,child) for child in reversed(record.get(children_field) or []))
    if not gaps:
        result.append(event('coverage','coverage_closed',{'expected_events':len(result),'watermark':stable_id(result),
            'capabilities':producer['capabilities']}))
    return result,gaps


def enrich_triage_report(root,producer_ref,report,*,records=None):
    """Runs only for a newly emitted report; it never mutates diagnostic inputs."""
    from .uve_triage_store import load_config
    config=load_config(root)
    bundle=contracts(config); producer=bundle['emit_policy']['producers'][producer_ref]
    project=config.document(producer['project_binding_ref'])['project_id'] if 'project_binding_ref' in producer else producer['project_id']
    at=report['generated_at']
    if records is None:
        records=[]
        for key in producer['record_fields']:
            value=report
            for segment in key.split('.'):
                value=value.get(segment) if isinstance(value,dict) else None
            if isinstance(value,list):
                records.extend(value)
    events,gaps=triage_events(config,producer_ref,report,source_run_id=report.get('run_id') or at,
        occurred_at=at,project_id=project,records=records)
    opened=next(row for row in events if row['event_type']=='session_opened')
    from .uve_fractal_universal import discover
    extra, generated_gaps, termination = discover(
        config, producer_ref, report, records, occurred_at=at, project_id=project,
        session_id=opened['session_id'])
    if termination is not None:
        if generated_gaps or extra:
            events=[row for row in events if row['event_type']!='coverage_closed']
        events.extend(extra)
        gaps.extend(generated_gaps)
        report['discovery_termination']=termination
    report['project_id']=project
    report[bundle['manifest']['block_field']]=events
    report['discovery_emit_gaps']=gaps
    return report


def advisor_events(config,record):
    bundle=contracts(config)
    advisor_ref=bundle['emit_policy']['advisor_producer_ref']
    producer=bundle['emit_policy']['producers'][advisor_ref]
    project=config.document(producer['project_binding_ref'])['project_id']
    if record.get('project_id')!=project:
        raise ContractError('advisor_native_project_mismatch')
    identity={key:record[key] for key in producer['candidate_identity_fields']}
    identity_hash=stable_id(identity)
    session=stable_id(advisor_ref,record['proposal_id'],record['created_at'],record)
    at=instant(record['created_at'])
    def event(key,kind,payload):
        return make_event(config,advisor_ref,stable_id(session,key),project,session,kind,payload,at)
    opened=event('session','session_opened',{'session_id':session,'subject_hash':identity_hash,
        'config_hash':sha256(json_text(config.spec).encode()),'policy_hash':bundle['contract_sha256'],
        'environment':producer['diagnostic_environment'],'expected_producers':[advisor_ref]})
    kind='expansion_proposal'
    candidate=stable_id(project,producer['source_system_id'],kind,identity_hash,producer['candidate_identity_version'])
    if 'candidate_origin' not in producer:
        raise ContractError('candidate_origin_missing')
    generated=event('generation','candidate_generated',{'generation_id':stable_id(session,'generation'),'candidate_id':candidate,
        'candidate_kind':kind,'identity_hash':identity_hash,'identity_version':producer['candidate_identity_version'],
        'attempt_id':session,'candidate_origin':producer['candidate_origin'],'proposal_id':record['proposal_id'],'origin_ref':record['proposal_id']})
    events=[opened,generated]
    closed=event('coverage','coverage_closed',{'expected_events':len(events),'watermark':stable_id(*events),'capabilities':producer['capabilities']})
    return [*events,closed]


def append_advisor_outbox(conn,config,record):
    """Called in the same source transaction as the successful generation write."""
    for envelope in advisor_events(config,record):
        raw=json_text(envelope); digest=sha256(raw.encode())
        stored=conn.execute('SELECT payload_sha256 FROM discovery_outbox WHERE event_id=?',(envelope['event_id'],)).fetchone()
        if stored and stored[0]!=digest:
            raise ContractError('advisor_outbox_payload_conflict')
        conn.execute('INSERT OR IGNORE INTO discovery_outbox VALUES(?,?,?,?)',(envelope['event_id'],raw,digest,envelope['occurred_at']))


def advisor_reconciliation(db,source_rows,*,source_watermark,source_system_id):
    """Identity/content reconciliation, preserving index-only historical sources."""
    if not isinstance(source_system_id,str) or not source_system_id:
        raise ContractError('advisor_source_namespace_required')
    source={str(row['proposal_id']):row for row in source_rows}
    indexed={row['proposal_id']:dict(row) for row in db.execute('SELECT p.*,e.root_kind,e.uri_relative FROM proposals p JOIN evidence_refs e ON e.evidence_id=p.source_ref')}
    comparable=('parent_scenario','strategy_id','status','proposal_outcome')
    mismatches=[]
    for key in sorted(source.keys() & indexed.keys()):
        fields=[field for field in comparable if source[key].get(field)!=indexed[key].get(field)]
        payload=json.loads(source[key]['record_json'])
        projected=json.loads(indexed[key]['record_json'])
        fields.extend(field for field in projected if projected[field]!=payload.get(field))
        if fields:
            mismatches.append({'proposal_id':key,'fields':sorted(set(fields)),'index_origin':{'root_kind':indexed[key]['root_kind'],'uri_relative':indexed[key]['uri_relative']}})
    return {'source_system_id':source_system_id,'source_watermark':source_watermark,
        'index_only':[{'proposal_id':key,'origin':{'root_kind':indexed[key]['root_kind'],'uri_relative':indexed[key]['uri_relative']}} for key in sorted(indexed.keys()-source.keys())],
        'source_only':sorted(source.keys()-indexed.keys()),'content_mismatches':mismatches,
        'compared_ids':len(source.keys() & indexed.keys()),'cutover_ready':not mismatches and not(source.keys()-indexed.keys()) and not(indexed.keys()-source.keys()),
        'authority_limit':'Read-only reconciliation; different captures/source universes are not proof of data loss and do not authorize deletion or read_primary cutover.'}
