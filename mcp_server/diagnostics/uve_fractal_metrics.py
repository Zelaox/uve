"""Manifest/view-owned semantic metrics with explicit scope, coverage and unknowns."""
from __future__ import annotations

import json
import re
from contextlib import nullcontext

from .uve_fractal_contracts import ContractError, contracts, instant
from .uve_fractal_summary import snapshot_identity
from .uve_triage_store import json_text, open_store, sha256, utc_now


def _coverage(db,bundle,metric,sessions,end,*,explicit_session,origin):
    if metric['authority']=='indexed_subset':
        return 'indexed_subset',[]
    if not explicit_session:
        return 'partial',['expected_discovery_population_not_declared']
    if not sessions:
        return 'missing',['requested_session_not_found']
    capability=metric['capability']; reasons=[]
    for session in sessions:
        required=[producer for producer in json.loads(session['expected_producers_json'])
                  if capability in bundle['emit_policy']['producers'][producer]['capabilities']]
        if not required:
            reasons.append('capability_not_in_session_contract:'+capability)
            continue
        for producer in required:
            rows=db.execute('''SELECT c.* FROM discovery_coverage c JOIN events e ON e.event_id=c.event_id
                              WHERE c.session_id=? AND c.producer_ref=? AND c.occurred_at<? AND json_extract(e.payload_json,'$.maturity')=? ORDER BY c.occurred_at DESC''',
                            (session['session_id'],producer,end,origin)).fetchall()
            total=db.execute("SELECT COUNT(*) FROM events WHERE subsystem='fractal_discovery' AND event_name!='coverage_closed' AND json_extract(payload_json,'$.session_id')=? AND json_extract(payload_json,'$.producer_ref')=? AND json_extract(payload_json,'$.maturity')=? AND observed_at<?",(session['session_id'],producer,origin,end)).fetchone()[0]
            if not any(row['expected_events']==total and capability in json.loads(row['capabilities_json']) for row in rows):
                reasons.append('missing_or_outdated_producer_coverage:'+producer)
        unresolved=db.execute('''SELECT 1 FROM discovery_ingest_rejects d JOIN run_evidence re ON re.evidence_id=d.evidence_id
            WHERE re.run_id=? AND NOT EXISTS(SELECT 1 FROM events e WHERE e.event_id=d.event_id) LIMIT 1''',(session['run_id'],)).fetchone()
        if unresolved:
            reasons.append('unresolved_source_events')
    return ('partial' if reasons else 'complete'),reasons


def native_metrics(config,*,project=None,session_id=None,start=None,end=None,origin='native',environment=None,_connection=None):
    bundle=contracts(config)
    if origin not in bundle['lifecycle']['maturities']:
        raise ContractError('unknown_metric_origin')
    lower=instant(start) if start else None
    upper=instant(end) if end else utc_now()
    if lower is not None and lower>=upper:
        raise ContractError('invalid_capture_window')
    if bundle['metrics']['lifecycle_contract_sha256']!=sha256(json_text(bundle['lifecycle']).encode()):
        raise ContractError('lifecycle_views_require_a_new_migration')
    with (nullcontext(_connection) if _connection is not None else open_store(config,readonly=True)) as db:
        if _connection is None:
            db.execute('BEGIN')
        snapshot=snapshot_identity(db)
        sessions=db.execute('SELECT * FROM discovery_sessions WHERE (? IS NULL OR project_id=?) AND (? IS NULL OR session_id=?) AND opened_at<? AND (? IS NULL OR environment=?)',
                            (project,project,session_id,session_id,upper,environment,environment)).fetchall()
        metrics={}; failures=[]
        for definition in bundle['metrics']['definitions']:
            name=definition['view_ref']
            if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*',name):
                raise ContractError('invalid_registered_view_identifier')
            registered=db.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name=?",(name,)).fetchone()
            # View definitions have canonical LF line endings across SQLite hosts.
            definition_hash=sha256(registered['sql'].replace('\r\n','\n').strip().rstrip(';').encode()) if registered else None
            reasons=[]
            metric={'metric_id':definition['metric_id'],'definition_version':bundle['metrics']['schema_version'],'unit':definition['unit'],
                'scope':{'project_id':project,'session_id':session_id,'origin':origin,'environment':environment,'population':'indexed_subset' if definition['authority']=='indexed_subset' else 'declared_discovery_sessions'},
                'window':{'start_inclusive':lower,'end_exclusive':upper,'measurement':'state_at_cutoff' if definition['aggregation']=='latest' else 'events_in_window'},
                'view_ref':name,'view_sha256':definition_hash,'snapshot_id':snapshot['snapshot_id'],'contract_sha256':bundle['contract_sha256'],
                'maturity':definition['authority'] if definition['authority']=='indexed_subset' else origin,'value':None,'observed_value':None,
                'coverage_state':'missing','denominator_ref':{'session_ids':[row['session_id'] for row in sessions]} if session_id else None,
                'evidence_refs':[],'reason_refs':reasons}
            metrics[definition['metric_id']]=metric
            if not registered or definition_hash!=definition['view_definition_sha256']:
                reasons.append('required_view_missing_or_changed'); failures.append(definition['metric_id']); continue
            if not definition['supported']:
                metric['coverage_state']='unsupported'; reasons.append(definition['unsupported_reason']); continue
            params=[project,project,session_id,session_id,upper]
            query=f'SELECT * FROM "{name}" WHERE (? IS NULL OR project_id=?) AND (? IS NULL OR session_id=?) AND julianday(occurred_at)<julianday(?)'
            if definition['aggregation']!='latest' and lower:
                query+=' AND julianday(occurred_at)>=julianday(?)'; params.append(lower)
            if definition['authority']!='indexed_subset':
                query+=' AND maturity=?'; params.append(origin)
                if environment is not None:
                    query+=' AND session_id IN (SELECT session_id FROM discovery_sessions WHERE environment=?)'
                    params.append(environment)
            elif origin!='native':
                metric['coverage_state']='unsupported'; reasons.append('index_provenance_cannot_be_partitioned_by_reconstruction_origin'); continue
            elif environment is not None:
                metric['coverage_state']='unsupported'; reasons.append('indexed_finding_environment_not_bound'); continue
            rows=[dict(row) for row in db.execute(query,params)]
            if definition['aggregation']=='latest':
                latest={}
                for row in rows:
                    key=row['entity_id']
                    if key not in latest or row['sequence']>latest[key]['sequence']:
                        latest[key]=row
                rows=list(latest.values())
            if definition['metric_id']=='failure_modes':
                from .uve_triage_ingest import engine_diagnostic_codes
                registered_codes=engine_diagnostic_codes(config,bundle['ingest'])
                mapping=config.document(config.policy('summary_ref')['classification_ref'])
                registered_codes|={row['lab_finding_code'] for row in mapping['mappings']}
                unknown=sorted({row['entity_id'] for row in rows if row['entity_id'] not in registered_codes})
                metric['unknown_taxonomy_codes']=unknown
                if unknown:
                    reasons.append('unregistered_taxonomy_codes_present')
                rows=[row for row in rows if row['entity_id'] in registered_codes]
            eligible=[]
            for row in rows:
                if not row['measure'] and definition['aggregation']!='max':
                    continue
                if row['proof_id']:
                    try:
                        from .uve_fractal_events import validate_claim_proof
                        proof=db.execute('SELECT * FROM discovery_claim_proofs WHERE proof_id=?',(row['proof_id'],)).fetchone()
                        session=db.execute('SELECT * FROM discovery_sessions WHERE session_id=?',(row['session_id'],)).fetchone()
                        if proof is None or session is None:
                            raise ContractError('claim_binding_missing')
                        validate_claim_proof(db,config,bundle,json.loads(proof['proof_json']),session,proof['claim_kind'],as_of=upper)
                        metric['evidence_refs'].append(proof['gate_receipt_ref'])
                    except (ContractError,ValueError,OSError,KeyError,TypeError) as exc:
                        reasons.append('claim_not_current:'+str(exc)); continue
                eligible.append(row)
            observed=max((row['measure'] for row in eligible),default=None) if definition['aggregation']=='max' else len({row['entity_id'] for row in eligible})
            metric['observed_value']=observed
            coverage,gaps=_coverage(db,bundle,definition,sessions,upper,explicit_session=session_id is not None,origin=origin)
            reasons.extend(gaps)
            if reasons and coverage in ('complete','indexed_subset'):
                coverage='partial'
            metric['coverage_state']=coverage
            if coverage in ('complete','indexed_subset'):
                metric['value']=observed
            if definition['aggregation']=='max' and observed is None:
                reasons.append('depth_undefined_for_empty_forest')
        complete=not failures and all(row['coverage_state'] in ('complete','indexed_subset','unsupported') for row in metrics.values())
        return {'schema_version':'uve_fractal_discovery_metrics_report.v1','mode':'native','observed_at':utc_now(),
            'db_path':str(config.database),'scope':{'project_id':project,'session_id':session_id,'origin':origin,'environment':environment},
            'snapshot':snapshot,'metrics':metrics,'required_view_failures':failures,
            'collection_status':'complete_for_declared_supported_metrics' if complete else 'not_verified',
            'verification_status':'not_verified','uve_status':'not_verified',
            'authority_limit':'Metric collection is observational; independent UVE gate decisions and release readiness are separate.'}
