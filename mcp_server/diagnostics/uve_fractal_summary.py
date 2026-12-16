"""Read-only multi-axis Lab verification reports; original receipts retain authority."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from .uve_fractal_contracts import contracts, instant
from .uve_triage_proof import evidence_document
from .uve_triage_store import json_text, open_store, sha256, stable_id, utc_now


def _engine_validate(config,gate):
    """The installed engine, not the renderer, checks current receipt authority."""
    command=('import json,sys; from agent_training.uve.gate_evaluator import validate_stored_gate; '
             'g=json.load(sys.stdin); raise SystemExit(0 if validate_stored_gate(g, expected_decision=g["decision"]) else 2)')
    binding=config.policy('lab_binding_ref')
    process=subprocess.run([sys.executable,'-B','-c',command],input=json_text(gate),cwd=config.pipeline,
        env={**os.environ,binding['lab_root_env_key']:str(config.root),'PYTHONPATH':str(config.pipeline),'PYTHONDONTWRITEBYTECODE':'1'},
        capture_output=True,text=True,timeout=_validation_timeout(config,gate))
    return process.returncode==0


def select_current(records):
    """Do not let an old approval hide a newer rejection or an unordered attempt."""
    grouped={}; gaps=[]; selected=[]
    for row in records:
        grouped.setdefault(row['scope_key'],[]).append(row)
    for key,items in grouped.items():
        if len(items)>1:
            if any(row['attempt_at'] is None for row in items):
                gaps.append({'scope_key':key,'reason':'attempt_order_not_established'})
                continue
            ordered=sorted(items,key=lambda row:(row['attempt_at'],row.get('evaluation_at') or ''))
            coordinates=[(row['attempt_at'],row.get('evaluation_at')) for row in ordered]
            duplicated_attempt=len({row['attempt_at'] for row in ordered})!=len(ordered)
            if len(set(coordinates))!=len(coordinates) or (duplicated_attempt and any(row.get('evaluation_at') is None for row in ordered)):
                gaps.append({'scope_key':key,'reason':'attempt_order_ambiguous'})
                continue
            chosen=ordered[-1]
        else:
            chosen=items[0]
        if chosen.get('ungated_required_attempts'):
            gaps.append({'scope_key':key,'reason':'required_probe_attempt_without_compatible_gate',
                         'probe_run_ids':[row['probe_run_id'] for row in chosen['ungated_required_attempts']]})
            continue
        if chosen['freshness']!='current':
            gaps.append({'scope_key':key,'reason':'no_current_compatible_receipt'})
            continue
        selected.append(chosen)
    return selected,gaps


def _bind_acceptance(config,row):
    """Use metadata only after the engine has verified the profile's recorded hashes."""
    reference=Path(row['profile_ref'])
    path=reference if reference.is_absolute() else config.pipeline/reference
    if path!=path.resolve() or not path.is_relative_to(config.root):
        raise ValueError('acceptance_profile_outside_bound_source_root')
    profile=config.document(path.relative_to(config.root).as_posix())
    from .uve_triage_sources import identifier
    acceptance=identifier(profile.get('acceptance_id'))
    # Labels aid grouping; only a registry entry with the exact profile bytes can
    # confer release eligibility. A caller-chosen acceptance_id is not authority.
    expected=config.document(config.policy('fractal_discovery_ref')['summary_policy_ref'])['expected_scope_contracts']
    digest=sha256(path.read_bytes())
    row['release_eligible']=any(all(entry.get(key)==value for key,value in {
        'project_id':row['project_id'],'environment':row['environment'],'acceptance_id':acceptance,
        'gate_id':row['gate_id'],'profile_ref':path.relative_to(config.root).as_posix(),'profile_sha256':digest}.items())
        for entry in expected)
    row['scope_binding']='registered_acceptance' if row['release_eligible'] else 'profile_only'
    if acceptance:
        row['acceptance_id']=acceptance
        row['scope_key']=stable_id(row['project_id'],row['environment'],acceptance,row['gate_id'],row['target_delivery_binding'])



def _validation_timeout(config, gate):
    """Use a domain's registered command budget for its original gate validation."""
    proof=config.policy('proof_ref'); budgets=[]
    for reference in proof.get('validation_timeout_binding_refs',[]):
        binding=config.document(reference)
        if binding['uve_gate_id']!=gate['gate_id']:
            continue
        pipeline=config.path(binding['uve_training_pipeline_relative_from_lab'])
        if pipeline.resolve()!=config.pipeline.resolve():
            raise ValueError('validation_timeout_engine_binding_mismatch')
        profile=json.loads((pipeline/binding['uve_profile_relative_in_pipeline']).read_text(encoding='utf-8-sig'))
        registered=config.document((pipeline/proof['gate_manifest_ref_in_pipeline']).relative_to(config.root).as_posix())['gates'][gate['gate_id']]
        for probe_id in registered['required_probe_ids']:
            command_ref=profile['command_probe_refs'][probe_id]
            command=json.loads((pipeline/command_ref).read_text(encoding='utf-8-sig'))
            budget=command['timeout_seconds']
            if not isinstance(budget,(int,float)) or isinstance(budget,bool) or budget<=0:
                raise ValueError('registered_validation_budget_invalid')
            budgets.append(budget)
    return max(budgets) if budgets else proof['timeout_seconds']


def _profile_path(config, reference):
    path=Path(reference)
    return (path if path.is_absolute() else config.pipeline/path).resolve()


def _original_attempts(db,config,project):
    """Read indexed originals and the registered native store, without writing either."""
    from .uve_triage_store import within
    from .uve_triage_sources import identifier
    originals={}; gaps=[]; failed_projects=set()
    indexed=db.execute('SELECT p.*,r.project_id FROM probe_results p JOIN runs r USING(run_id) '
                       'WHERE (? IS NULL OR r.project_id=?)',(project,project)).fetchall()
    def retain(document,source,index=None):
        key=document['probe_run_id'];subject=document['subject_identity']
        if identifier(subject.get('project_id'))!=subject.get('project_id') or not subject.get('project_id'):
            raise ValueError('native_probe_project_identity_missing_or_invalid')
        if index is not None and (key!=index['probe_run_id'] or subject['project_id']!=index['project_id'] or
                                  subject['identity_sha256']!=index['subject_identity_hash'] or document['probe']['probe_id']!=index['probe_ref']):
            raise ValueError('indexed_native_probe_binding_mismatch')
        if project is not None and subject['project_id']!=project:
            return
        if any(not identifier(value) for value in (key,subject.get('environment'),subject.get('identity_sha256'),document.get('probe',{}).get('probe_id'))) or not isinstance(document.get('profile_ref'),str) or not document['profile_ref'].strip():
            raise ValueError('native_probe_assertion_scope_missing_or_invalid')
        delivery=document.get('toctou',{}).get('runtime_delivery_binding_sha256')
        if delivery is not None and (not identifier(delivery) or not isinstance(delivery,str)):
            raise ValueError('native_probe_delivery_binding_invalid')
        normalized={key:value for key,value in document.items() if not key.startswith('_')}
        digest=sha256(json_text(normalized).encode())
        if key in originals and originals[key]['canonical_sha256']!=digest:
            failed_projects.add(subject['project_id'])
            gaps.append({'reason':'probe_identity_payload_collision','probe_run_id':key,'project_id':subject['project_id']})
        else:
            originals.setdefault(key,{'document':document,'canonical_sha256':digest,'source_refs':[]})['source_refs'].append(source)
    for item in indexed:
        try:
            source,document=evidence_document(db,config,item['receipt_ref'])
            if source['root_kind']!='pipeline':
                continue
            retain(document,{'evidence_id':item['receipt_ref'],'root_kind':source['root_kind'],
                             'relative':source['uri_relative'],'content_sha256':source['content_sha256']},item)
        except (OSError,ValueError,KeyError,TypeError) as exc:
            failed_projects.add(item['project_id'])
            gaps.append({'reason':'original_probe_collection_failed:'+str(exc),'evidence_id':item['receipt_ref'],'project_id':item['project_id']})
    try:
        log=config.document((config.pipeline/config.policy('ingest_ref')['uve_log_root_ref_in_pipeline']).relative_to(config.root).as_posix())['log_dir']
        directory=within(config.pipeline,Path(log)/'probes')
        if not directory.is_dir():
            raise ValueError('registered_original_probe_directory_missing')
        paths=list(directory.glob('*.json'))
        for path in paths:
            try:
                raw=path.read_bytes();document=json.loads(raw)
                if path.stem!=document['probe_run_id']:
                    raise ValueError('native_probe_filename_identity_mismatch')
                retain(document,{'root_kind':'pipeline','relative':path.relative_to(config.pipeline).as_posix(),'content_sha256':sha256(raw)})
            except (OSError,ValueError,KeyError,TypeError) as exc:
                gaps.append({'reason':'native_probe_collection_failed:'+str(exc),'source_ref':str(path)})
                failed_projects.add(None)
    except (OSError,ValueError,KeyError,TypeError) as exc:
        gaps.append({'reason':'native_probe_store_collection_failed:'+str(exc)})
        failed_projects.add(None)
    return list(originals.values()),gaps,failed_projects



def _same_assertion_profile(config,row,probe,cache):
    reference=probe['profile_ref'];subject=probe['subject_identity']
    if _profile_path(config,reference)==_profile_path(config,row['profile_ref']):
        return True
    if (subject.get('configuration_sha256') and subject['configuration_sha256']==row.get('configuration_sha256') and
            subject['identity_sha256']==row.get('subject_identity_hash')):
        return True
    inventory=subject.get('workspace_files_inventory_sha256')
    if not inventory or inventory!=row.get('workspace_inventory') or not row.get('acceptance_id'):
        return False
    path=_profile_path(config,reference)
    if not path.is_relative_to(config.root):
        raise ValueError('attempt_profile_outside_bound_source_root')
    profile=config.document(path.relative_to(config.root).as_posix())
    if profile.get('acceptance_id')!=row['acceptance_id']:
        return False
    if reference not in cache:
        command=('import json,sys; from agent_training.uve.bundle import configuration_hash; '
                 'print(json.dumps(configuration_hash(sys.argv[1])))')
        binding=config.policy('lab_binding_ref')
        result=subprocess.run([sys.executable,'-B','-c',command,reference],cwd=config.pipeline,
            env={**os.environ,binding['lab_root_env_key']:str(config.root),'PYTHONPATH':str(config.pipeline),'PYTHONDONTWRITEBYTECODE':'1'},
            capture_output=True,text=True,timeout=config.policy('proof_ref')['timeout_seconds'],check=True)
        cache[reference]=json.loads(result.stdout)
    if cache[reference]!=subject.get('configuration_sha256'):
        raise ValueError('attempt_acceptance_profile_configuration_changed')
    return True


def _attempt_coverage(config,records,attempts,cutoff,failed_projects):
    """A required later observation needs its own compatible original gate decision.

    Absence of a gate never becomes a synthetic UVE rejection. The original gate
    remains history, with current assertion coverage blocked by the original probe.
    """
    proof=config.policy('proof_ref')
    manifest=config.document((config.pipeline/proof['gate_manifest_ref_in_pipeline']).relative_to(config.root).as_posix())['gates']
    profile_cache={}
    for row in records:
        row['ungated_required_attempts']=[]
        if None in failed_projects or row['project_id'] in failed_projects:
            row['freshness']='not_verified';row['reason_refs'].append('original_probe_population_incomplete')
        if not row.get('profile_ref') or not row.get('attempt_at') or row['gate_id'] not in manifest:
            continue
        required=manifest[row['gate_id']]['required_probe_ids']
        for original in attempts:
            probe=original['document'];subject=probe['subject_identity']
            if (subject.get('project_id') and subject['project_id']!=row['project_id']) or (subject.get('environment') and subject['environment']!=row.get('environment')) or (probe.get('probe',{}).get('probe_id') and probe['probe']['probe_id'] not in required):
                continue
            try:
                if not _same_assertion_profile(config,row,probe,profile_cache):
                    continue
            except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
                row['freshness']='not_verified';row['reason_refs'].append('attempt_scope_binding_unresolved:'+str(exc))
                continue
            delivery=probe.get('toctou',{}).get('runtime_delivery_binding_sha256')
            if delivery and row.get('target_delivery_binding') and delivery!=row['target_delivery_binding']:
                continue
            time=probe.get('completed_at') or probe.get('observed_at')
            at=instant(time) if time else None
            if at is not None and (at>=cutoff or at<row['attempt_at']):
                continue
            # The gate's actual required references, not an arbitrary index link,
            # establish coverage. Future or stale gates cannot cover this attempt.
            covered=any(other['gate_id']==row['gate_id'] and other.get('profile_ref') and
                _profile_path(config,other['profile_ref'])==_profile_path(config,probe['profile_ref']) and
                other.get('subject_identity_hash')==subject.get('identity_sha256') and
                other.get('target_delivery_binding')==row.get('target_delivery_binding') and
                probe['probe_run_id'] in other.get('original_probe_ids',[]) and other.get('evaluation_at') and
                other['evaluation_at']<cutoff and other['freshness']=='current' for other in records)
            if covered:
                continue
            row['ungated_required_attempts'].append({'probe_run_id':probe['probe_run_id'],
                'reported_verdict':probe.get('verdict'),'attempt_at':at,'subject_identity_hash':subject.get('identity_sha256'),
                'reason':'required_probe_attempt_without_compatible_gate','source_refs':original['source_refs']})


def snapshot_identity(db):
    ledger=[tuple(row) for row in db.execute('SELECT migration_id,content_sha256 FROM schema_migrations ORDER BY migration_id')]
    evidence=[tuple(row) for row in db.execute('SELECT evidence_id,content_sha256 FROM evidence_refs ORDER BY evidence_id')]
    batches=[tuple(row) for row in db.execute('SELECT batch_id,finished_at FROM ingest_batches ORDER BY batch_id')]
    events=[tuple(row) for row in db.execute('SELECT event_id,content_sha256 FROM events ORDER BY event_id')]
    return {'snapshot_id':stable_id(ledger,evidence,batches,events),'migration_ledger':ledger,'ingest_watermarks':batches,
            'method':'single_read_transaction; snapshot_id hashes indexed identities, not a global cross-DB snapshot'}


def verification_summary(config,*,project=None,environment=None,cutoff=None,validation_limit=None):
    bundle=contracts(config); policy=bundle['summary_policy']
    maximum=config.policy('adapter_ref')['max_query_rows']
    budget=maximum if validation_limit is None else validation_limit
    if type(budget) is not int or not 0<=budget<=maximum:
        raise ValueError('Validation budget outside configured query bound')
    end=instant(cutoff) if cutoff else utc_now()
    with open_store(config,readonly=True) as db:
        db.execute('BEGIN')
        snapshot=snapshot_identity(db)
        links=db.execute('''SELECT g.*,e.root_kind,e.uri_relative,e.content_sha256,r.project_id,r.started_at
          FROM gate_links g JOIN evidence_refs e ON e.evidence_id=g.gate_receipt_ref
          JOIN probe_results p USING(probe_run_id) JOIN runs r ON r.run_id=p.run_id
          WHERE (? IS NULL OR r.project_id=?) ORDER BY g.observed_at DESC,g.gate_receipt_ref''',(project,project)).fetchall()
        receipts={}; gaps=[]; validations=0
        for link in links:
            evidence_id=link['gate_receipt_ref']
            if evidence_id in receipts:
                receipts[evidence_id]['linked_probe_ids'].append(link['probe_run_id'])
                continue
            row={'evidence_id':evidence_id,'source_namespace':link['root_kind'],'recorded_decision':link['decision'],
                 'gate_id':link['gate_id'],'linked_probe_ids':[link['probe_run_id']],'freshness':'not_verified',
                 'attempt_at':None,'evaluation_at':None,'release_eligible':False,'reason_refs':[],'project_id':link['project_id'],'source_evidence_ids':[evidence_id]}
            try:
                source,gate=evidence_document(db,config,evidence_id)
                row['original_gate_id']=gate['trust_chain_ref']; row['recorded_decision']=gate['decision']
                row['original_probe_ids']=[ref['probe_run_id'] for ref in gate['probe_receipt_refs']]
                if gate['gate_id']!=row['gate_id']:
                    raise ValueError('indexed_native_gate_id_mismatch')
                row['content_sha256']=source['content_sha256']; row['subject_identity_hash']=gate['subject_identity_sha256']
                row['canonical_receipt_sha256']=sha256(json_text(gate).encode())
                row['evaluation_at']=instant(gate['evaluated_at']) if gate.get('evaluated_at') else None
                if row['evaluation_at'] and row['evaluation_at']>=end:
                    continue
                if cutoff is not None and row['evaluation_at'] is None:
                    raise ValueError('native_gate_time_missing_for_requested_cutoff')
                row['evaluator_ref']=gate.get('gate_evaluator_ref')
                if gate.get('gate_evaluator_ref') not in bundle['proof']['allowed_evaluator_refs']:
                    raise ValueError('independent_evaluator_binding_unrecognized')
                probe_rows=[]
                for ref in gate['probe_receipt_refs']:
                    indexed=db.execute('SELECT receipt_ref FROM probe_results WHERE probe_run_id=?',(ref['probe_run_id'],)).fetchone()
                    if indexed is None:
                        raise ValueError('required_probe_not_indexed')
                    _,probe=evidence_document(db,config,indexed['receipt_ref'])
                    probe_rows.append(probe)
                if not probe_rows:
                    raise ValueError('gate_has_no_probe_receipts')
                first=probe_rows[0]; subject=first['subject_identity']
                if any(probe['subject_identity']!=subject for probe in probe_rows):
                    raise ValueError('mixed_gate_subjects')
                row['project_id']=subject['project_id']; row['environment']=subject['environment']
                row['profile_ref']=first['profile_ref']; row['candidate_hash']=subject['identity_sha256']
                row['configuration_sha256']=subject.get('configuration_sha256')
                row['workspace_inventory']=subject.get('workspace_files_inventory_sha256')
                row['target_delivery_binding']=first.get('toctou',{}).get('runtime_delivery_binding_sha256')
                # Only a domain-declared artifact mapping captured in the original
                # probe can satisfy whole-Lab delivery. No inference from local files.
                artifact_sets=[probe.get('observation',{}).get('runtime_artifacts') for probe in probe_rows]
                if artifact_sets and all(value is not None and value==artifact_sets[0] for value in artifact_sets):
                    row['runtime_artifacts']=artifact_sets[0]
                native_times=[probe.get('completed_at') or probe.get('observed_at') for probe in probe_rows]
                if all(native_times):
                    row['attempt_at']=max(instant(value) for value in native_times)
                elif cutoff is not None:
                    raise ValueError('native_attempt_time_missing_for_requested_cutoff')
                row['scope_key']=stable_id(row['project_id'],row['environment'],row['profile_ref'],gate['gate_id'],row['target_delivery_binding'])
                # Preserve the same assertion grouping even when the latest
                # receipt fails current-source validation; it must block an old pass.
                _bind_acceptance(config,row)
                if row['attempt_at'] and row['attempt_at']>=end:
                    continue
                if environment is not None and row['environment']!=environment:
                    continue
                if project is not None and row['project_id']!=project:
                    raise ValueError('indexed_native_project_mismatch')
                if source['root_kind']!='pipeline':
                    raise ValueError('foreign_engine_binding_unresolved')
                if row['attempt_at'] is None or row['evaluation_at'] is None:
                    row['reason_refs'].append('native_attempt_or_gate_time_missing')
                elif validations>=budget:
                    row['reason_refs'].append('validation_budget_exhausted')
                else:
                    validations+=1
                    if _engine_validate(config,gate):
                        row['freshness']='current'
                        _bind_acceptance(config,row)
                    else:
                        row['reason_refs'].append('installed_engine_revalidation_failed')
            except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
                row['reason_refs'].append(str(exc))
            row.setdefault('scope_key',stable_id(row['project_id'],row['gate_id'],'binding_unknown',evidence_id))
            receipts[evidence_id]=row
        # A copied receipt is one historical gate; its probe fan-out is retained separately.
        deduplicated={}
        for row in receipts.values():
            key=(row['source_namespace'],row.get('original_gate_id',row['evidence_id']),row.get('canonical_receipt_sha256',row.get('content_sha256')))
            if key in deduplicated:
                deduplicated[key]['linked_probe_ids']=sorted(set(deduplicated[key]['linked_probe_ids']+row['linked_probe_ids']))
                deduplicated[key]['source_evidence_ids']=sorted(set(deduplicated[key]['source_evidence_ids']+row['source_evidence_ids']))
            else:
                deduplicated[key]=row
        historical=list(deduplicated.values())
        identities={}
        for row in historical:
            identities.setdefault((row['source_namespace'],row.get('original_gate_id')),[]).append(row)
        for identity,rows in identities.items():
            if identity[1] is not None and len(rows)>1:
                for row in rows:
                    row['freshness']='not_verified'; row['reason_refs'].append('receipt_identity_payload_collision')
        attempts,attempt_gaps,failed_projects=_original_attempts(db,config,project)
        gaps.extend(attempt_gaps)
        _attempt_coverage(config,historical,attempts,end,failed_projects)
        selected,selection_gaps=select_current(historical)
        gaps.extend(selection_gaps)
        gaps.extend({'evidence_id':row['evidence_id'],'reason':reason} for row in historical for reason in row['reason_refs'])
        if not policy['expected_scope_contracts']:
            gaps.append({'reason':'expected_scope_denominator_unconfigured'})
        if policy['release_contract'] is None:
            gaps.append({'reason':'release_contract_unconfigured'})
        findings=[dict(row) for row in db.execute('''SELECT f.diagnostic_code,f.certainty,COUNT(*) n FROM findings f
          JOIN runs r USING(run_id) WHERE (? IS NULL OR r.project_id=?) GROUP BY f.diagnostic_code,f.certainty''',(project,project))]
        discovery_gaps=[dict(row) for row in db.execute('''SELECT DISTINCT d.rejection_id,d.event_id,d.disposition,d.reason FROM discovery_ingest_rejects d
          JOIN run_evidence re ON re.evidence_id=d.evidence_id JOIN runs r USING(run_id)
          WHERE (? IS NULL OR r.project_id=?) AND NOT EXISTS(SELECT 1 FROM events e WHERE e.event_id=d.event_id)''',(project,project))]
        native_sessions=[dict(row) for row in db.execute('SELECT session_id,project_id,subject_hash,environment,opened_at FROM discovery_sessions WHERE (? IS NULL OR project_id=?) AND (? IS NULL OR environment=?) AND opened_at<?',(project,project,environment,environment,end))]
        source_watermarks=[dict(row) for row in db.execute('''SELECT DISTINCT c.* FROM discovery_source_cursors c
          JOIN run_evidence re ON re.evidence_id=c.evidence_id JOIN runs r USING(run_id)
          WHERE (? IS NULL OR r.project_id=?) ORDER BY source_system_id,source_stream_id''',(project,project))]
        indexed_probes=[dict(row) for row in db.execute('''SELECT reported_verdict,outcome,COUNT(*) n FROM probe_results p
          JOIN runs r USING(run_id) WHERE (? IS NULL OR r.project_id=?) GROUP BY reported_verdict,outcome''',(project,project))]
        from .uve_fractal_metrics import native_metrics
        discovery=native_metrics(config,project=project,environment=environment,end=end,_connection=db)
        native=discovery['metrics']
        # Readiness is evaluated only against declared scope requirements, never majority/volume.
        release=policy['release_contract']; readiness='not_verified'
        release_evaluation=None
        if release is not None and 'contract_ref' in release:
            from .uve_fractal_release import evaluate_release
            observed=[row[0] for row in db.execute('SELECT DISTINCT project_id FROM runs')]
            release_evaluation=evaluate_release(config,release['contract_ref'],historical,end,observed_projects=observed)
            readiness=release_evaluation['status']
            if project is not None or environment is not None:
                readiness='not_verified'
                gaps.append({'reason':'filtered_report_cannot_approve_whole_lab_release'})
            gaps.extend({'reason':reason,'requirement_id':row['requirement_id'],'project_id':row['project_id']}
                        for row in release_evaluation['requirements'] for reason in row['reason_refs'])
        elif release is not None:
            required=release['required_scope_keys']
            actual={row['scope_key']:row for row in selected}
            missing=[key for key in required if key not in actual]
            if not required or missing:
                gaps.append({'reason':'required_release_scopes_missing','scope_keys':missing})
            elif any(not actual[key]['release_eligible'] for key in required):
                gaps.append({'reason':'release_scope_has_no_bound_acceptance_identity'})
            elif any(actual[key]['recorded_decision']=='rejected' for key in required):
                readiness='rejected'
            elif all(actual[key]['recorded_decision']=='approved' for key in required):
                readiness='approved'
        current_approvals=[row for row in selected if row['recorded_decision']=='approved']
        return {'schema_version':policy['report_schema'],'generated_at':utc_now(),'cutoff':end,
            'scope':{'project_id':project,'environment':environment},'snapshot':snapshot,'contract_sha256':bundle['contract_sha256'],
            'original_gate_history':historical,'gate_link_rows':len(links),'unique_gate_receipts':len(historical),
            'current_scope_decisions':selected,'verified_scopes':current_approvals,
            'scoped_uve_approvals':len(current_approvals),'rejected_gates':sum(row['recorded_decision']=='rejected' for row in historical),
            'not_verified_gates':sum(row['recorded_decision']=='not_verified' for row in historical),
            'triage_findings':findings,'confirmed_findings':None,'confirmed_findings_reason':'claim_specific_finding_confirmation_contract_unconfigured',
            'probe_attempt_coverage':{'source':'indexed_originals_and_registered_native_probe_store','original_attempts_read':len(attempts),
                'state':'partial' if attempt_gaps else 'complete_for_registered_store',
                'scope_limit':'This does not discover unregistered engines or foreign receipt stores.'},
            'indexed_probe_outcomes':indexed_probes,'discovery_sessions':native_sessions,
            'generation_events_observed':native['generated_candidates']['observed_value'],
            'discovery_metrics':discovery,'open_branches':native['open_branches'],
            'resolution_state':{'verified_repairs':native['verified_repairs'],'repair_candidates':native['repair_candidates']},
            'indexed_context_scope':{'project_id':project,'environment':None,'population':'historical_index_context_at_snapshot',
                                     'limit':'Legacy TRIAGE findings and probe outcome totals are project-scoped context; they do not establish environment-specific current authority.'},
            'coverage':{'state':'partial' if gaps or discovery_gaps else 'complete','expected_scope_contracts':policy['expected_scope_contracts'],
                        'denominator':len(policy['expected_scope_contracts']) if policy['expected_scope_contracts'] else None,
                        'gate_validations_run':validations,'gate_validation_budget':budget},
            'coverage_gaps':gaps+discovery_gaps,'source_watermarks':source_watermarks,'database_dispositions':policy['database_dispositions'],
            'overall_release_readiness':readiness,'uve_status':readiness,'triage_status':'analysis_completed',
            'release_evaluation':release_evaluation,
            'discovery_completeness':'partial' if gaps or discovery_gaps else 'complete_for_declared_scope',
            'authority_limit':'Current scoped decisions retain original UVE authority; this report cannot approve other candidates, environments, claims or releases.'}
