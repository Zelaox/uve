"""Opt-in historical replay. A certainty label never creates a discovery graph."""
from __future__ import annotations

import json
from pathlib import Path

from .uve_fractal_contracts import ContractError,contracts,validate_event
from .uve_fractal_events import publish_export
from .uve_triage_sources import Source,raw_source
from .uve_triage_store import sha256,stable_id,within


def backfill(config,paths,*,root_kind='lab',expected_hashes=None,apply=False):
    bundle=contracts(config); policy=config.document(bundle['manifest']['backfill_ref'])
    if expected_hashes is not None and len(expected_hashes)!=len(paths):
        raise ContractError('source_hash_input_count_mismatch')
    if apply and (expected_hashes is None or len(expected_hashes)!=len(paths)):
        raise ContractError('apply_requires_one_reviewed_source_hash_per_input')
    if apply and policy['allow_explicit_replay'] is not True:
        raise ContractError('historical_replay_disabled_by_policy')
    if root_kind not in policy['root_kinds']:
        raise ContractError('unregistered_historical_root_kind')
    root=config.root if root_kind=='lab' else config.pipeline
    bridge=config.document(bundle['ingest']['bridge_ref'])
    trust=config.document(bridge['evidence_trust_catalog_ref'])
    allowed=[root/relative for relative in trust['allowed_read_roots_relative']] if root_kind=='lab' else [root/config.document(
        config.policy('lab_binding_ref')['training_pipeline_relative_from_repo']+'/'+bundle['ingest']['uve_log_root_ref_in_pipeline'])['log_dir']]
    results=[]
    for index,value in enumerate(paths):
        path=Path(value)
        path=(path if path.is_absolute() else root/path).resolve()
        row={'source':str(path),'status':'not_verified','events':0,'gap_refs':[]}
        results.append(row)
        try:
            relative=path.relative_to(root)
            path=within(root,relative)
            if not any(path.is_relative_to(base.resolve()) for base in allowed):
                raise ContractError('source_outside_registered_evidence_roots')
            source=Source({'source_type':'historical_discovery_source'},path,root)
            raw=raw_source(source,bundle['ingest']['max_source_bytes'])
            digest=sha256(raw); row['source_sha256']=digest
            if expected_hashes is not None and digest!=expected_hashes[index]:
                raise ContractError('historical_source_hash_changed')
            document=json.loads(raw)
            field=bundle['manifest']['block_field']
            if not isinstance(document,dict) or field not in document:
                raise ContractError('source_has_no_native_discovery_structure; certainty_and_run_links_are_insufficient')
            project=(document.get('subject_identity') or {}).get('project_id') or document.get('project_id')
            if not project:
                raise ContractError('historical_native_project_binding_missing')
            events=document[field]
            if not isinstance(events,list) or len(events)>bundle['ingest']['max_records_per_source']:
                raise ContractError('historical_event_budget_or_shape_invalid')
            for event in events:
                validate_event(config,bundle,event,native_project=project)
                if event['project_id']!=project:
                    raise ContractError('historical_project_mismatch')
            row.update(status='ready_to_replay',events=len(events),native_events=sum(event['maturity']=='native' for event in events),
                       reconstructed_events=sum(event['maturity']=='historical_reconstructed' for event in events))
            if apply and events:
                from .uve_triage_ingest import ingest
                stream=stable_id('historical-replay',root_kind,relative.as_posix(),digest)
                exported=publish_export(config,events,stream,digest,origin_metadata={'mode':'historical_replay',
                    'source_root_kind':root_kind,'source_uri_relative':relative.as_posix(),'source_sha256':digest,
                    'preserved_native_event_ids':True,'preserved_event_times_and_maturity':True})
                result=ingest(config,batch_label=policy['batch_label'],source_types=[policy['export_source_type']],selected_paths=[str(exported)])
                row.update(status='replayed' if result['integrity_check_ok'] else 'not_verified',export=str(exported),ingest=result)
            elif apply:
                row['status']='explicit_empty_source'
        except (ContractError,ValueError,OSError,KeyError,TypeError) as exc:
            row['status']='not_verified'; row['gap_refs'].append(str(exc))
    return {'schema_version':policy['report_schema'],'dry_run':not apply,'mode':'historical_replay',
        'ok':all(row['status']!='not_verified' for row in results),'sources':results,
        'authority_limit':'Original semantic IDs, source hashes and times are preserved. Missing structure stays a gap; replay creates no UVE approval or causal confirmation.'}
