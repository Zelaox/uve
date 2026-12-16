"""Semantic discovery events: immutable envelopes, scoped projections and replay."""
from __future__ import annotations

import json
import os
import sqlite3
import uuid

from .uve_fractal_contracts import ContractError, contracts, instant, producer_project, validate_event
from .uve_triage_store import json_text, sha256, stable_id, utc_now

SUBSYSTEM = 'fractal_discovery'


def make_event(config, producer_ref, native_event_id, project_id, session_id, event_type, payload, occurred_at, *, maturity='native'):
    bundle=contracts(config)
    producer=producer_project(config,bundle,producer_ref,project_id)
    event={'schema_version':bundle['emit_policy']['envelope_schema'],'producer_ref':producer_ref,
           'producer_version':bundle['manifest']['producer_version'],'native_event_id':native_event_id,
           'source_system_id':producer['source_system_id'],'project_id':project_id,'session_id':session_id,
           'event_type':event_type,'payload':payload,'occurred_at':instant(occurred_at),'maturity':maturity}
    event['event_id']=stable_id(*[event[key] for key in bundle['emit_policy']['idempotency_fields']])
    validate_event(config,bundle,event,native_project=project_id)
    return event


def _one(db,sql,values,reason):
    row=db.execute(sql,values).fetchone()
    if row is None:
        raise ContractError(reason)
    return row


def _text(payload,*names):
    for name in names:
        if not isinstance(payload.get(name),str) or not payload[name].strip():
            raise ContractError('invalid_semantic_field:'+name)


def _node(db,node,session):
    return _one(db,'SELECT * FROM discovery_nodes WHERE node_id=? AND session_id=?',(node,session),'pending_node_dependency')


def _transition(db,bundle,kind,entity,event,payload,proof_id=None):
    table,id_field=('discovery_node_states','node_id') if kind=='node' else ('hypothesis_lifecycle','hypothesis_id')
    row=db.execute(f'SELECT to_state,sequence,occurred_at FROM {table} WHERE {id_field}=? ORDER BY sequence DESC LIMIT 1',(entity,)).fetchone()
    if row is None:
        raise ContractError('pending_lifecycle_dependency')
    previous=payload['from_state']; target=payload['to_state']
    if row['to_state']!=previous or target not in bundle['lifecycle'][kind]['transitions'].get(previous,[]):
        raise ContractError('invalid_lifecycle_transition')
    if instant(event['occurred_at'])<row['occurred_at']:
        raise ContractError('out_of_order_transition')
    values=(event['event_id'],entity,previous,target,payload['reason_ref'],instant(event['occurred_at']),row['sequence']+1)
    if kind=='hypothesis':
        db.execute('INSERT INTO hypothesis_lifecycle VALUES(?,?,?,?,?,?,?,?)',(*values,proof_id))
    else:
        db.execute('INSERT INTO discovery_node_states VALUES(?,?,?,?,?,?,?)',values)


def validate_claim_proof(db,config,bundle,proof,session,claim_kind,*,as_of=None):
    """Use original current UVE evidence and an explicit claim-specific contract."""
    from .uve_triage_proof import evidence_document, validate_gate
    if not isinstance(proof,dict):
        raise ContractError('claim_proof_required')
    rule=bundle['summary_policy']['claim_contracts'].get(proof.get('contract_ref'))
    if not rule or rule['claim_kind']!=claim_kind or rule['project_id']!=session['project_id']:
        raise ContractError('claim_contract_missing_or_wrong_scope')
    gate_row,gate=evidence_document(db,config,proof['gate_receipt_ref'])
    if gate_row['root_kind']!='pipeline':
        raise ContractError('gate_authority_root_mismatch')
    validate_gate(config,config.pipeline/gate_row['uri_relative'],gate_row['content_sha256'])
    probe_row=_one(db,'SELECT * FROM probe_results WHERE probe_run_id=?',(proof['probe_run_id'],),'pending_probe_dependency')
    _,probe=evidence_document(db,config,probe_row['receipt_ref'])
    if as_of is not None:
        if not probe.get('completed_at') or not gate.get('evaluated_at'):
            raise ContractError('claim_proof_native_time_binding_missing')
        if instant(probe['completed_at'])>instant(as_of) or instant(gate['evaluated_at'])>instant(as_of):
            raise ContractError('claim_proof_after_claim_capture')
    if (gate['gate_id']!=rule['gate_id'] or probe['profile_ref']!=rule['profile_ref'] or
        probe['probe']['probe_id']!=rule['probe_id'] or probe['subject_identity']['identity_sha256']!=session['subject_hash'] or
        probe['subject_identity']['project_id']!=session['project_id'] or probe['subject_identity']['environment']!=session['environment'] or
        gate['subject_identity_sha256']!=session['subject_hash'] or proof['candidate_hash']!=session['subject_hash']):
        raise ContractError('claim_candidate_or_assertion_mismatch')
    link=_one(db,'SELECT * FROM gate_links WHERE probe_run_id=? AND gate_receipt_ref=?',
              (proof['probe_run_id'],proof['gate_receipt_ref']),'pending_gate_link')
    if not link['checked'] or link['decision']!='approved' or probe_row['outcome']!='pass':
        raise ContractError('unchecked_claim_gate')
    assertions=rule['required_observations']
    if not assertions or any(probe.get('observation',{}).get(key)!=value for key,value in assertions.items()):
        raise ContractError('claim_discriminator_not_satisfied')
    if rule['require_witness']:
        witness_row,witness=evidence_document(db,config,proof['witness_receipt_ref'])
        if witness_row['root_kind']!='pipeline' or witness['gate_id']!=rule['witness_gate_id'] or witness['subject_identity_sha256']!=session['subject_hash']:
            raise ContractError('claim_witness_scope_mismatch')
        validate_gate(config,config.pipeline/witness_row['uri_relative'],witness_row['content_sha256'])
    proof_id=stable_id(proof,claim_kind)
    if not db.execute('SELECT 1 FROM discovery_claim_proofs WHERE proof_id=?',(proof_id,)).fetchone():
        db.execute('INSERT INTO discovery_claim_proofs VALUES(?,?,?,?,?,?,?,?)',(proof_id,proof['contract_ref'],claim_kind,
            proof['gate_receipt_ref'],proof['probe_run_id'],proof['candidate_hash'],json_text(proof),utc_now()))
    return proof_id


def _reachable(db,table,start_column,end_column,start,end,where='',extra=()):
    return db.execute(f'''WITH RECURSIVE paths(id) AS (
      SELECT {end_column} FROM {table} WHERE {start_column}=? {where}
      UNION SELECT e.{end_column} FROM {table} e JOIN paths p ON e.{start_column}=p.id {where.replace('AND ','WHERE ',1) if where else ''}
    ) SELECT 1 FROM paths WHERE id=? LIMIT 1''',(start,*extra,*extra,end)).fetchone() is not None


def _project(db,config,bundle,event,run_id,evidence_id):
    payload=event['payload']; kind=event['event_type']; session_id=event['session_id']; eid=event['event_id']; at=instant(event['occurred_at'])
    project=event['project_id']
    if kind=='session_opened':
        _text(payload,'subject_hash','config_hash','policy_hash','environment')
        expected=payload['expected_producers']
        if payload['session_id']!=session_id or not isinstance(expected,list) or not expected or len(expected)!=len(set(expected)):
            raise ContractError('invalid_expected_producers')
        if event['producer_ref'] not in expected or not set(expected)<=bundle['emit_policy']['producers'].keys():
            raise ContractError('unknown_expected_producer')
        db.execute('INSERT INTO discovery_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?)',(session_id,run_id,project,event['source_system_id'],
            payload['subject_hash'],payload['config_hash'],payload['policy_hash'],payload['environment'],json_text(expected),at,eid))
        return
    session=_one(db,'SELECT * FROM discovery_sessions WHERE session_id=? AND project_id=?',(session_id,project),'pending_session_dependency')
    if event['producer_ref'] not in json.loads(session['expected_producers_json']):
        raise ContractError('producer_outside_session_contract')
    if at<session['opened_at']:
        raise ContractError('event_precedes_session')
    if kind=='candidate_generated':
        _text(payload,'generation_id','candidate_id','identity_hash','identity_version','attempt_id')
        if payload['candidate_kind'] not in bundle['lifecycle']['candidate_kinds']:
            raise ContractError('unknown_candidate_kind')
        if payload['candidate_origin'] not in bundle['lifecycle']['candidate_origins']:
            raise ContractError('unknown_candidate_origin')
        expected=stable_id(project,event['source_system_id'],payload['candidate_kind'],payload['identity_hash'],payload['identity_version'])
        if payload['candidate_id']!=expected:
            raise ContractError('candidate_identity_mismatch')
        if db.execute('SELECT 1 FROM candidate_generations WHERE session_id=? AND native_attempt_id=?',(session_id,payload['attempt_id'])).fetchone():
            raise ContractError('generation_attempt_already_recorded')
        for name in bundle['lifecycle'].get('candidate_kind_requirements', {}).get(payload['candidate_kind'], []):
            _text(payload, name)
        if 'finding_fingerprint' in bundle['lifecycle'].get('candidate_kind_requirements', {}).get(payload['candidate_kind'], []):
            _one(db,'SELECT 1 FROM findings f JOIN runs r USING(run_id) WHERE finding_fingerprint=? AND r.project_id=?',
                 (payload['finding_fingerprint'],project),'pending_repair_finding')
        db.execute('INSERT OR IGNORE INTO candidate_identities VALUES(?,?,?,?,?,?)',(expected,project,event['source_system_id'],payload['candidate_kind'],payload['identity_hash'],payload['identity_version']))
        db.execute('INSERT INTO candidate_generations VALUES(?,?,?,?,?,?)',(payload['generation_id'],expected,session_id,payload['attempt_id'],eid,at))
    elif kind=='node_created':
        _text(payload,'node_id','question','discriminator_ref')
        parent=payload['parent_node_id']
        if parent is not None:
            _node(db,parent,session_id)
        db.execute('INSERT INTO discovery_nodes VALUES(?,?,?,?,?,?,?)',(payload['node_id'],session_id,parent,payload['question'],payload['discriminator_ref'],eid,at))
        db.execute('INSERT INTO discovery_node_states VALUES(?,?,?,?,?,?,?)',(eid,payload['node_id'],None,bundle['lifecycle']['node']['initial'],'source_question',at,0))
        if parent is not None:
            db.execute('INSERT INTO discovery_edges VALUES(?,?,?,?,?,?)',(stable_id(parent,payload['node_id'],'expansion'),session_id,parent,payload['node_id'],'expansion',eid))
    elif kind=='node_transition':
        _text(payload,'reason_ref'); _node(db,payload['node_id'],session_id)
        if payload['to_state'] in bundle['lifecycle'].get('evidence_required_states', []):
            refs=payload.get('supporting_refs')
            if not isinstance(refs, list) or not refs:
                raise ContractError('answered_evidence_required')
        _transition(db,bundle,'node',payload['node_id'],event,payload)
    elif kind=='edge_created':
        source=payload['from_node_id']; target=payload['to_node_id']; edge_kind=payload['edge_kind']
        _node(db,source,session_id); node=_node(db,target,session_id)
        if edge_kind not in bundle['lifecycle']['edge_kinds'] or source==target:
            raise ContractError('invalid_edge_kind_or_self_edge')
        if edge_kind=='expansion' and node['parent_node_id']!=source:
            raise ContractError('second_expansion_parent')
        if edge_kind in ('expansion','depends_on') and _reachable(db,'discovery_edges','from_node_id','to_node_id',target,source,'AND edge_kind=?',(edge_kind,)):
            raise ContractError('graph_cycle')
        if not db.execute('SELECT 1 FROM discovery_edges WHERE from_node_id=? AND to_node_id=? AND edge_kind=?',(source,target,edge_kind)).fetchone():
            db.execute('INSERT INTO discovery_edges VALUES(?,?,?,?,?,?)',(payload['edge_id'],session_id,source,target,edge_kind,eid))
    elif kind=='hypothesis_created':
        _text(payload,'hypothesis_id','statement','criterion_ref'); _node(db,payload['node_id'],session_id)
        db.execute('INSERT INTO hypotheses VALUES(?,?,?,?,?,?)',(payload['hypothesis_id'],payload['node_id'],payload['statement'],payload['criterion_ref'],eid,at))
        db.execute('INSERT INTO hypothesis_lifecycle VALUES(?,?,?,?,?,?,?,?)',(eid,payload['hypothesis_id'],None,bundle['lifecycle']['hypothesis']['initial'],'source_hypothesis',at,0,None))
    elif kind=='hypothesis_transition':
        _text(payload,'reason_ref')
        hypothesis=_one(db,'SELECT h.* FROM hypotheses h JOIN discovery_nodes n USING(node_id) WHERE hypothesis_id=? AND session_id=?',
                        (payload['hypothesis_id'],session_id),'pending_hypothesis_dependency')
        proof_id=None
        if payload['to_state']=='confirmed':
            proof=payload.get('proof')
            rule=bundle['summary_policy']['claim_contracts'].get(proof.get('contract_ref')) if isinstance(proof,dict) else None
            if not rule or rule.get('criterion_ref')!=hypothesis['criterion_ref'] or rule.get('hypothesis_statement')!=hypothesis['statement']:
                raise ContractError('hypothesis_statement_or_criterion_does_not_match_proof_contract')
            if not isinstance(proof.get('candidate_id'), str) or proof.get('candidate_id') != payload.get('candidate_id'):
                raise ContractError('claim_candidate_or_assertion_mismatch')
            proof_id=validate_claim_proof(db,config,bundle,proof,session,'hypothesis_confirmation',as_of=at)
        if payload['to_state']=='rejected':
            discriminator=payload.get('falsification',{})
            if discriminator.get('criterion_ref')!=hypothesis['criterion_ref'] or not discriminator.get('evidence_ids') or discriminator.get('result')!='falsified' or not discriminator.get('check_ref'):
                raise ContractError('falsification_evidence_required')
            for ref in discriminator['evidence_ids']:
                _one(db,'SELECT 1 FROM evidence_refs WHERE evidence_id=?',(ref,),'pending_falsification_evidence')
        _transition(db,bundle,'hypothesis',payload['hypothesis_id'],event,payload,proof_id)
    elif kind=='branch_pruned':
        _node(db,payload['node_id'],session_id); _text(payload,'policy_ref','uncertainty_ref')
        if payload['reason_code'] not in bundle['lifecycle']['prune_reasons']:
            raise ContractError('unknown_prune_reason')
        current=_one(db,'SELECT to_state FROM discovery_node_states WHERE node_id=? ORDER BY sequence DESC LIMIT 1',(payload['node_id'],),'pending_node_state')
        transition={'from_state':current['to_state'],'to_state':'pruned','reason_ref':payload['policy_ref']}
        _transition(db,bundle,'node',payload['node_id'],event,transition)
        db.execute('INSERT INTO branch_pruning_events VALUES(?,?,?,?,?,?)',(eid,payload['node_id'],payload['reason_code'],payload['policy_ref'],payload['uncertainty_ref'],at))
    elif kind=='lineage_created':
        parent=payload['parent_generation_id']; child=payload['child_generation_id']
        if parent==child:
            raise ContractError('lineage_cycle')
        rows=db.execute('SELECT s.project_id FROM candidate_generations g JOIN discovery_sessions s USING(session_id) WHERE generation_id IN (?,?)',(parent,child)).fetchall()
        if len(rows)!=2:
            raise ContractError('pending_generation_dependency')
        if any(row['project_id']!=project for row in rows) or payload['relation_kind'] not in bundle['lifecycle']['lineage_kinds']:
            raise ContractError('lineage_scope_or_kind_mismatch')
        if parent==child or _reachable(db,'candidate_lineage','parent_generation_id','child_generation_id',child,parent):
            raise ContractError('lineage_cycle')
        db.execute('INSERT INTO candidate_lineage VALUES(?,?,?,?)',(eid,parent,child,payload['relation_kind']))
    elif kind=='cross_project_discovery':
        from .uve_triage_proof import evidence_document
        _node(db,payload['node_id'],session_id); _text(payload,'claim_ref')
        members=payload['members']; known={row['project_id'] for row in bundle['project_registry']['projects']}
        if not isinstance(members,list) or len({row['project_id'] for row in members})<2 or len({row['project_id'] for row in members})!=len(members):
            raise ContractError('multiple_distinct_project_members_required')
        db.execute('INSERT INTO cross_project_discoveries VALUES(?,?,?,?,?)',(payload['discovery_id'],payload['node_id'],payload['claim_ref'],eid,at))
        for member in members:
            if member['project_id'] not in known:
                raise ContractError('unregistered_member_project')
            _,document=evidence_document(db,config,member['evidence_id'])
            native=(document.get('subject_identity') or {}).get('project_id') or document.get('project_id')
            if native!=member['project_id']:
                raise ContractError('cross_project_evidence_binding_mismatch')
            db.execute('INSERT OR IGNORE INTO projects(project_id,binding_manifest_ref) VALUES(?,?)',(native,bundle['manifest']['project_registry_ref']))
            db.execute('INSERT INTO cross_project_discovery_members VALUES(?,?,?)',(payload['discovery_id'],native,member['evidence_id']))
    elif kind=='coverage_closed':
        expected=payload['expected_events']; producer=bundle['emit_policy']['producers'][event['producer_ref']]
        if type(expected) is not int or expected<0 or not isinstance(payload['capabilities'],list) or not set(payload['capabilities'])<=set(producer['capabilities']):
            raise ContractError('invalid_coverage_declaration')
        _text(payload,'watermark')
        count=db.execute("SELECT COUNT(*) FROM events WHERE subsystem=? AND json_extract(payload_json,'$.session_id')=? AND json_extract(payload_json,'$.producer_ref')=? AND json_extract(payload_json,'$.maturity')=? AND event_name!='coverage_closed'",(SUBSYSTEM,session_id,event['producer_ref'],event['maturity'])).fetchone()[0]
        if count!=expected:
            raise ContractError('coverage_event_count_mismatch')
        db.execute('INSERT INTO discovery_coverage VALUES(?,?,?,?,?,?,?)',(session_id,event['producer_ref'],expected,payload['watermark'],json_text(payload['capabilities']),eid,at))
    elif kind=='repair_verified':
        from .uve_triage_proof import _matching_fingerprints,evidence_document
        candidate=_one(db,'SELECT * FROM candidate_identities WHERE candidate_id=? AND project_id=? AND candidate_kind=?',
                       (payload['candidate_id'],project,'repair'),'pending_repair_candidate')
        if candidate['identity_hash']!=session['subject_hash']:
            raise ContractError('repair_artifact_does_not_match_verified_subject')
        proof=payload['proof']
        if not isinstance(proof,dict):
            raise ContractError('claim_proof_required')
        declared=db.execute('''SELECT 1 FROM candidate_generations g JOIN events e ON e.event_id=g.event_id
          WHERE g.session_id=? AND g.candidate_id=? AND json_extract(e.payload_json,'$.payload.finding_fingerprint')=?
          AND json_extract(e.payload_json,'$.payload.repair_claim_ref')=?''',
          (session_id,payload['candidate_id'],payload['finding_fingerprint'],proof.get('contract_ref'))).fetchone()
        if not declared:
            raise ContractError('repair_claim_not_declared_for_candidate_and_finding')
        proof_id=validate_claim_proof(db,config,bundle,proof,session,'repair_resolution',as_of=at)
        probe=_one(db,'SELECT * FROM probe_results WHERE probe_run_id=?',(proof['probe_run_id'],),'pending_repair_probe')
        _,receipt=evidence_document(db,config,probe['receipt_ref'])
        _,gate=evidence_document(db,config,proof['gate_receipt_ref'])
        matches=set(_matching_fingerprints(db,config.policy('proof_ref'),receipt,probe,gate['gate_id']))
        if payload['finding_fingerprint'] not in matches:
            raise ContractError('fingerprint_bound_resolution_contract_missing')
        db.execute('INSERT OR IGNORE INTO resolution_links VALUES(?,?,?,?)',(payload['finding_fingerprint'],proof['probe_run_id'],proof['gate_receipt_ref'],utc_now()))
        db.execute('INSERT INTO discovery_resolution_links VALUES(?,?,?,?,?)',(eid,proof_id,payload['finding_fingerprint'],proof['gate_receipt_ref'],payload['candidate_id']))
    elif kind=='emergence_assessed':
        raise ContractError('emergence_criterion_and_evaluator_unassigned')
    else:
        raise ContractError('unsupported_projection')


def ingest_events(db,config,events,run_id,evidence_id,*,native_project=None,stream_id=None,watermark=None):
    if not db.in_transaction:
        raise ContractError('ingest_requires_caller_transaction')
    bundle=contracts(config)
    if not isinstance(events,list) or len(events)>bundle['ingest']['max_records_per_source']:
        raise ContractError('event_budget_exceeded')
    bound=_one(db,'SELECT project_id FROM runs WHERE run_id=?',(run_id,),'unknown_bound_run')['project_id']
    _one(db,'SELECT 1 FROM evidence_refs WHERE evidence_id=?',(evidence_id,),'unbound_ingest_source')
    result={'accepted':0,'replayed':0,'rejected':0,'pending':0,'reasons':[]}
    for event in events:
        raw=json_text(event); event_id=event.get('event_id') if isinstance(event,dict) else None
        db.execute('SAVEPOINT fractal_event')
        try:
            validate_event(config,bundle,event,native_project=native_project)
            if event['project_id']!=bound:
                raise ContractError('source_run_project_mismatch')
            existing=db.execute('SELECT payload_json FROM events WHERE event_id=?',(event_id,)).fetchone()
            if existing:
                if existing['payload_json']!=raw:
                    raise ContractError('idempotency_payload_conflict')
                result['replayed']+=1
            else:
                db.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)',(event_id,run_id,instant(event['occurred_at']),SUBSYSTEM,event['event_type'],event['session_id'],raw,evidence_id,sha256(raw.encode())))
                _project(db,config,bundle,event,run_id,evidence_id)
                result['accepted']+=1
            db.execute('INSERT OR IGNORE INTO discovery_event_sources VALUES(?,?)',(event_id,evidence_id))
        except (ContractError,KeyError,TypeError,ValueError,sqlite3.Error) as exc:
            db.execute('ROLLBACK TO fractal_event')
            reason=str(exc)
            disposition='pending' if reason.startswith('pending_') else 'rejected'
            result[disposition]+=1
            result['reasons'].append({'event_id':event_id,'reason':reason,'disposition':disposition})
            db.execute('INSERT OR IGNORE INTO discovery_ingest_rejects VALUES(?,?,?,?,?,?,?)',
                (stable_id(evidence_id,event_id,sha256(raw.encode()),reason),evidence_id,event_id,sha256(raw.encode()),disposition,reason,utc_now()))
        finally:
            db.execute('RELEASE fractal_event')
    if stream_id is not None and watermark is not None and not result['pending'] and not result['rejected'] and events:
        systems={event['source_system_id'] for event in events}
        if len(systems)!=1:
            raise ContractError('cursor_stream_source_mismatch')
        db.execute('INSERT INTO discovery_source_cursors VALUES(?,?,?,?,?) ON CONFLICT(source_system_id,source_stream_id) DO UPDATE SET watermark=excluded.watermark,evidence_id=excluded.evidence_id,updated_at=excluded.updated_at',
            (systems.pop(),stream_id,watermark,evidence_id,utc_now()))
    return result


def publish_export(config,events,stream_id,watermark,*,origin_metadata=None):
    """Immutable replayable spool; never opens a subject or index writer."""
    bundle=contracts(config)
    if not events:
        raise ContractError('empty_export')
    projects={event['project_id'] for event in events}
    if len(projects)!=1:
        raise ContractError('mixed_export_projects')
    document={'schema_version':bundle['manifest']['spool_schema'],'project_id':projects.pop(),
              'source_stream_id':stream_id,'watermark':watermark,bundle['manifest']['block_field']:events}
    if origin_metadata is not None:
        document['discovery_origin']=origin_metadata
    raw=json_text(document).encode()
    path=config.path(bundle['manifest']['spool_relative'])/(stable_id(stream_id,watermark).removeprefix('sha256:')+'.json')
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.'+uuid.uuid4().hex+'.pending')
    try:
        temporary.write_bytes(raw)
        try:
            if os.name == 'nt':
                os.rename(temporary, path)  # Windows rename fails if the destination exists.
            else:
                os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes()!=raw:
                raise ContractError('immutable_export_conflict')
    finally:
        temporary.unlink(missing_ok=True)
    return path
