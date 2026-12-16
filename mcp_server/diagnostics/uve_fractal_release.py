"""Whole-Lab release acceptance. Missing deployment/semantic authority fails closed."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from .uve_triage_store import sha256, stable_id
from .uve_fractal_contracts import ContractError, instant


def _validate_authority_inputs(config,contract):
    for reference,digest in contract.get('authority_input_hashes',{}).items():
        if sha256(config.path(reference).read_bytes())!=digest:
            raise ContractError('release_authority_input_changed:'+reference)


def load_release_contract(config, reference):
    contract=config.document(reference)
    if contract['schema_version']!='lab_release_contract.v1' or contract['scope']!='whole_lab':
        raise ContractError('unsupported_release_contract')
    _validate_authority_inputs(config,contract)
    projects=config.document(contract['project_registry_ref'])['projects']
    declared={row['project_id'] for row in contract['project_coverage']}
    if not {row['project_id'] for row in projects}<=declared:
        raise ContractError('release_project_denominator_incomplete')
    ids=[row['requirement_id'] for row in contract['requirements']]
    if not ids or len(ids)!=len(set(ids)):
        raise ContractError('release_requirements_empty_or_duplicate')
    supported={'uve_profile_gate','bound_delivery','semantic_review','engine_witness'}
    if any(row['kind'] not in supported or row['owner_project_id'] not in declared for row in contract['requirements']):
        raise ContractError('invalid_release_requirement_owner_or_kind')
    for project in declared:
        roles={row['role'] for row in contract['requirements'] if row['owner_project_id']==project}
        if not {'verification','runtime_and_delivery'}<=roles:
            raise ContractError('project_runtime_or_verification_requirement_missing:'+project)
    if not any(row['kind']=='semantic_review' and row['role']=='semantic_review' for row in contract['requirements']):
        raise ContractError('mandatory_independent_semantic_review_missing')
    for row in contract['requirements']:
        if row['role']=='runtime_and_delivery' and row['kind']!='bound_delivery':
            raise ContractError('runtime_role_requires_actual_bound_delivery')
    dispositions=contract['indexed_project_dispositions']
    if len({row['project_id'] for row in dispositions})!=len(dispositions):
        raise ContractError('duplicate_indexed_project_disposition')
    for row in dispositions:
        if row['disposition'] not in {'included','fixture','unresolved'} or not row['source_ref']:
            raise ContractError('invalid_project_disposition')
        if row['disposition']=='included' and row['owner_project_id'] not in declared:
            raise ContractError('included_project_owner_unknown')
        if row['disposition']=='included' and row.get('source_sha256'):
            if sha256(config.path(row['source_ref']).read_bytes())!=row['source_sha256']:
                raise ContractError('included_project_ownership_source_changed:'+row['project_id'])
        if row['disposition']=='fixture':
            original=config.document(row['source_ref'])
            fixture_envs=config.document(config.policy('fractal_discovery_ref')['summary_policy_ref'])['fixture_environments']
            if original.get('project_id')!=row['project_id'] or original.get('environment') not in fixture_envs:
                raise ContractError('fixture_disposition_not_bound_to_original_profile')
    return contract


def _selector(config, requirement):
    if 'binding_ref' in requirement:
        binding=config.document(requirement['binding_ref'])
        pipeline=config.path(binding[requirement['pipeline_key']])
        return {'project_id':binding['project_id'],'profile_ref':str((pipeline/binding[requirement['profile_key']]).resolve()),
                'gate_id':binding[requirement['gate_key']]}
    return requirement['selector']


def _select_requirement(config, requirement, records, cutoff, candidate=None):
    selector=_selector(config,requirement)
    if not selector or any(value is None for value in selector.values()):
        raise ContractError('registered_project_acceptance_profile_unassigned:'+requirement.get('source_ref',''))
    selected_subject=None
    if requirement.get('candidate_subject_required'):
        entry=next((entry for entry in (candidate or {}).get('components',[]) if entry['project_id']==requirement['owner_project_id']),None)
        selected_subject=entry.get('subject_identity_sha256') if entry else None
        if not selected_subject:
            raise ContractError('release_candidate_source_subject_unassigned')
    candidates=[]
    for row in records:
        def matches(key,value):
            observed=row.get(key)
            if key=='profile_ref' and isinstance(observed,str) and isinstance(value,str):
                original=Path(observed);expected=Path(value)
                original=original if original.is_absolute() else config.pipeline/original
                expected=expected if expected.is_absolute() else config.pipeline/expected
                return original.resolve()==expected.resolve()
            return observed==value
        if any(not matches(key,value) for key,value in selector.items()):
            continue
        if row.get('environment') in config.document(config.policy('fractal_discovery_ref')['summary_policy_ref'])['fixture_environments'] and requirement['evidence_class']!='implementation_fixture':
            continue
        if selected_subject and row.get('subject_identity_hash') and row['subject_identity_hash']!=selected_subject:
            continue
        if selected_subject and not row.get('subject_identity_hash'):
            raise ContractError('required_candidate_subject_identity_missing')
        if row.get('attempt_at') is None or row.get('evaluation_at') is None:
            raise ContractError('required_attempt_or_gate_time_missing')
        if instant(row['attempt_at'])>=cutoff or instant(row['evaluation_at'])>=cutoff:
            continue
        candidates.append(row)
    if not candidates:
        raise ContractError('required_original_gate_missing_or_incompatible')
    candidates.sort(key=lambda row:(row['attempt_at'],row['evaluation_at']))
    if len(candidates)>1 and (candidates[-1]['attempt_at'],candidates[-1]['evaluation_at'])==(candidates[-2]['attempt_at'],candidates[-2]['evaluation_at']):
        raise ContractError('required_attempt_order_ambiguous')
    selected=candidates[-1]
    blockers=[row for row in selected.get('ungated_required_attempts',[]) if not selected_subject or not row.get('subject_identity_hash') or row['subject_identity_hash']==selected_subject]
    if blockers:
        raise ContractError('required_probe_attempt_without_compatible_gate:'+','.join(row['probe_run_id'] for row in blockers))
    if selected['freshness']!='current':
        raise ContractError('latest_required_gate_not_current')
    if 'verification_contract_ref' in requirement:
        declared=config.document(requirement['verification_contract_ref'])
        profile_path=Path(selected['profile_ref'])
        ledger=config.path(declared['ledger_relative'])
        if not profile_path.is_relative_to(ledger):
            raise ContractError('implementation_profile_outside_registered_ledger')
        profile=config.document(profile_path.relative_to(config.root).as_posix())
        from scripts.uve.verify_observability import unobserved_directories
        ignores=declared['ignore_globs']+unobserved_directories(config.root,declared['watch_globs'])
        if profile['identity']['watch_globs']!=declared['watch_globs'] or set(profile['identity']['ignore_globs'])!=set(ignores):
            raise ContractError('implementation_profile_watch_contract_mismatch')
        command_path=Path(profile['command_probe_refs'][declared['probe_id']])
        command=config.document(command_path.relative_to(config.root).as_posix())
        argv=command['argv']
        if len(argv)<9 or not Path(argv[8]).is_relative_to(ledger):
            raise ContractError('implementation_command_fixture_root_invalid')
        expected=['{python}','-B','-m','pytest','-q','-p','no:cacheprovider','--basetemp',argv[8],
                  *declared['test_paths'],'-k',declared['slice_selectors'][selected['acceptance_id']]]
        if argv!=expected or command['expected_returncode']!=0 or command['timeout_seconds']!=declared['timeout_seconds']:
            raise ContractError('implementation_acceptance_command_mismatch')
    return selected


def _delivery(config, contract, requirement, candidate, records, cutoff):
    if not requirement.get('runtime_requirement_id'):
        raise ContractError('domain_runtime_release_contract_unassigned:'+requirement['source_ref'])
    entry=next((row for row in candidate.get('components',[]) if row['project_id']==requirement['owner_project_id']),None)
    if entry is None:
        raise ContractError('release_candidate_artifact_and_runtime_target_unassigned')
    if candidate.get('release_id')!=contract['release_id']:
        raise ContractError('release_candidate_contract_mismatch')
    if not entry.get('artifacts') or not entry.get('delivery_binding_sha256'):
        raise ContractError('release_artifact_or_delivery_binding_missing')
    owners=next(row['roots_relative'] for row in contract['project_coverage'] if row['project_id']==requirement['owner_project_id'])
    for artifact in entry['artifacts']:
        path=config.path(artifact['relative'])
        if not any(path.is_relative_to(config.path(relative)) for relative in owners):
            raise ContractError('release_artifact_outside_component_root')
        if not path.is_file() or sha256(path.read_bytes())!=artifact['sha256']:
            raise ContractError('release_artifact_missing_or_changed')
    runtime=next(row for row in contract['requirements'] if row['requirement_id']==requirement['runtime_requirement_id'])
    selected=_select_requirement(config,{**runtime,'evidence_class':'runtime'},records,cutoff,candidate)
    if selected.get('original_gate_id')!=entry.get('gate_receipt_id'):
        raise ContractError('release_candidate_references_superseded_gate')
    if selected.get('target_delivery_binding')!=entry['delivery_binding_sha256'] or not selected.get('target_delivery_binding'):
        raise ContractError('runtime_delivery_not_bound_to_original_gate')
    if selected.get('subject_identity_hash')!=entry['subject_identity_sha256']:
        raise ContractError('release_candidate_subject_mismatch')
    # The original runtime observation must explicitly bind these artifact bytes.
    # An opaque package/PID/selector hash alone cannot establish artifact delivery.
    observed=selected.get('runtime_artifacts')
    if observed is None or sorted(observed,key=lambda r:r['relative'])!=sorted(entry['artifacts'],key=lambda r:r['relative']):
        raise ContractError('original_runtime_artifact_mapping_missing_or_mismatched')
    return selected


def semantic_review(config, contract, *, cutoff=None):
    _validate_authority_inputs(config,contract)
    policy=config.document(contract['semantic_review_policy_ref'])
    assignment=config.document(policy['assignment_ref'])
    receipt=config.document(policy['receipt_ref'])
    if receipt['schema_version']!='lab_semantic_review.v1':
        raise ContractError('semantic_review_schema_invalid')
    if assignment['reviewer_task']!=receipt['reviewer_task'] or receipt['reviewer_task']==assignment['implementer_task']:
        raise ContractError('semantic_reviewer_not_independently_assigned')
    if receipt['implementer_task']!=assignment['implementer_task']:
        raise ContractError('semantic_review_implementer_mismatch')
    if receipt['heuristic_only'] is not False or receipt['verdict']!='approved':
        raise ContractError('independent_semantic_review_not_approved')
    if assignment['authorization_ref']!=receipt['authorization_ref']:
        raise ContractError('semantic_review_authorization_mismatch')
    required=set(policy['required_criteria'])
    results=receipt['criteria']
    if set(results)!=required or any(value!='approved' for value in results.values()):
        raise ContractError('semantic_review_criteria_incomplete')
    # Hashes are binding/integrity, not a substitute for an actual separate review.
    # The host assignment and retained raw reviewer output remain required evidence.
    expected=set(policy['input_refs'])
    if set(receipt['input_hashes'])!=expected:
        raise ContractError('semantic_review_input_coverage_incomplete')
    for reference,digest in receipt['input_hashes'].items():
        if sha256(config.path(reference).read_bytes())!=digest:
            raise ContractError('semantic_review_input_changed:'+reference)
    for reference in (receipt['raw_review_ref'],assignment['authorization_ref']):
        if not config.path(reference).is_file():
            raise ContractError('semantic_review_origin_evidence_missing')
    if receipt.get('unresolved_blocking_findings'):
        raise ContractError('semantic_review_blocking_findings_open')
    raw=config.path(receipt['raw_review_ref']).read_bytes()
    if sha256(raw)!=receipt['raw_review_sha256']:
        raise ContractError('raw_semantic_review_changed')
    original=json.loads(raw)
    for key in ('schema_version','verdict','criteria','input_hashes','reviewer_task','implementer_task',
                'authorization_ref','completed_at','heuristic_only','unresolved_blocking_findings'):
        if receipt[key]!=original[key]:
            raise ContractError('semantic_receipt_differs_from_original_reviewer_output')
    completed=instant(receipt['completed_at'])
    if completed<instant(assignment['assigned_at']) or (cutoff is not None and completed>=instant(cutoff)):
        raise ContractError('semantic_review_time_outside_capture')
    return {'reviewer_task':receipt['reviewer_task'],'receipt_ref':policy['receipt_ref'],'decision':'approved',
            'scope':'semantic design and intent review; runtime release requirements remain separate'}


def evaluate_release(config, reference, records, cutoff, *, observed_projects=()):
    contract=load_release_contract(config,reference);end=instant(cutoff)
    try: candidate=config.document(contract['candidate_ref'])
    except FileNotFoundError:candidate={}
    result=[]
    for requirement in contract['requirements']:
        row={'requirement_id':requirement['requirement_id'],'project_id':requirement['owner_project_id'],
             'role':requirement['role'],'status':'not_verified','evidence':[],'reason_refs':[]}
        try:
            if requirement['kind']=='uve_profile_gate':
                selected=_select_requirement(config,requirement,records,end,candidate)
                row['status']=selected['recorded_decision'];row['evidence']=[selected.get('original_gate_id')]
            elif requirement['kind']=='bound_delivery':
                selected=_delivery(config,contract,requirement,candidate,records,end)
                row['status']=selected['recorded_decision'];row['evidence']=[selected.get('original_gate_id')]
            elif requirement['kind']=='semantic_review':
                reviewed=semantic_review(config,contract,cutoff=end);row['status']='approved';row['evidence']=[reviewed['receipt_ref']]
            elif requirement['kind']=='engine_witness':
                # Witness is checked through its own original engine and never
                # substituted for the domain's runtime/delivery requirement.
                from .uve_fractal_summary import _engine_validate
                gate=config.document(requirement['original_gate_ref'])
                witness=config.document(requirement['source_ref'])
                if gate['gate_id']!=witness['golden_gate_id'] or gate['gate_evaluator_ref']!=witness['witness_evaluator_ref']:
                    raise ContractError('engine_witness_manifest_binding_mismatch')
                probe_refs=gate['probe_receipt_refs']
                binding=config.policy('lab_binding_ref')
                log=config.document(binding['training_pipeline_relative_from_repo']+'/'+config.policy('ingest_ref')['uve_log_root_ref_in_pipeline'])['log_dir']
                probes=[json.loads((config.pipeline/log/'probes'/(ref['probe_run_id']+'.json')).read_text(encoding='utf-8-sig')) for ref in probe_refs]
                if {row['probe']['probe_id'] for row in probes}!=set(witness['golden_probe_ids']):
                    raise ContractError('engine_witness_required_probe_set_mismatch')
                execution=config.document(requirement['original_execution_ref'])
                if execution['gate']!=gate or execution['approved'] is not True or execution['candidate_execution'].get('returncode')!=0 or Path(execution['candidate_root']).resolve()!=config.pipeline.resolve():
                    raise ContractError('engine_witness_execution_binding_mismatch')
                if gate['decision']!='approved' or not _engine_validate(config,gate):
                    raise ContractError('original_engine_witness_not_current')
                if not gate.get('evaluated_at') or instant(gate['evaluated_at'])>=end:
                    raise ContractError('engine_witness_time_outside_capture')
                row['status']='approved';row['evidence']=[requirement['original_gate_ref']]
        except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as exc:
            row['reason_refs'].append(str(exc))
        result.append(row)
    dispositions={row['project_id']:row for row in contract['indexed_project_dispositions']}
    unmapped=sorted(set(observed_projects)-dispositions.keys())
    for project in unmapped:
        result.append({'requirement_id':'unclassified:'+project,'project_id':project,'role':'coverage',
                       'status':'not_verified','evidence':[],'reason_refs':['observed_project_has_no_authoritative_release_disposition']})
    # Unresolved dispositions are requirements too; a label cannot exclude a project.
    for project in sorted(set(observed_projects)&dispositions.keys()):
        disposition=dispositions[project]
        if disposition['disposition']=='unresolved':
            result.append({'requirement_id':'disposition:'+project,'project_id':project,'role':'coverage',
                           'status':'not_verified','evidence':[disposition['source_ref']],'reason_refs':['project_ownership_or_fixture_disposition_unresolved']})
    status='rejected' if any(r['status']=='rejected' for r in result) else 'approved' if result and all(r['status']=='approved' for r in result) else 'not_verified'
    return {'schema_version':'lab_release_evaluation.v1','release_id':contract['release_id'],'scope':contract['scope'],
            'contract_ref':reference,'contract_sha256':sha256(config.path(reference).read_bytes()),'cutoff':end,'status':status,
            'required_count':len(result),'approved_count':sum(r['status']=='approved' for r in result),
            'requirements':result,'unclassified_projects':unmapped,
            'authority_limit':'Whole-Lab approval requires every declared project verification, actual runtime/delivery, and independent semantic review. Fixture passes and historical counts cannot substitute.'}
