"""Additive canonical-DB upgrade under kernel lease and SQLite writer quiescence."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import uuid

from .uve_fractal_contracts import ContractError,contracts
from .uve_triage_store import _execute_sql,json_text,migrate,sha256,utc_now
from mcp_server.lab_databases.resolver import resolve_path

ROW_LENGTH_PREFIX_BYTES = 8  # Fixed framing for this version's row-inventory SHA-256 stream.

def _data_inventory(db):
    import hashlib
    result={}
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        quoted='"'+name.replace('"','""')+'"'
        digest=hashlib.sha256(); count=0
        for row in db.execute('SELECT * FROM '+quoted+' ORDER BY rowid'):
            encoded=json.dumps(list(row),sort_keys=True,ensure_ascii=False,separators=(',',':'),
                               default=lambda value:{'sqlite_blob_hex':bytes(value).hex()}).encode()
            digest.update(len(encoded).to_bytes(ROW_LENGTH_PREFIX_BYTES,'big')); digest.update(encoded); count+=1
        result[name]={'rows':count,'content_sha256':'sha256:'+digest.hexdigest()}
    return result


def _migrate_one(config,system,backup_root,*,advisor_policy):
    path=resolve_path(system['system_id'],root=config.root,purpose='writer')
    if not path.is_file():
        raise ContractError('canonical_database_missing:'+system['system_id'])
    spec=config.spec if system['schema_kind']=='uve_index' else advisor_policy
    db=sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=spec['busy_timeout_ms']/1000,isolation_level=None)
    backup=backup_root/system['system_id']/(uuid.uuid4().hex+'-'+path.name)
    result={'system_id':system['system_id'],'database':str(path),'backup':str(backup),'started_at':utc_now()}
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        # A separate reader can take a WAL-aware backup while this connection prevents new writers.
        backup.parent.mkdir(parents=True,exist_ok=True)
        reader=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=spec['busy_timeout_ms']/1000)
        destination=sqlite3.connect(str(backup))
        try:
            reader.backup(destination)
            integrity=[row[0] for row in destination.execute('PRAGMA integrity_check')]
            foreign=[list(row) for row in destination.execute('PRAGMA foreign_key_check')]
            if integrity!=['ok'] or foreign:
                raise ContractError('backup_integrity_or_fk_failure')
            result['backup_integrity_check']=integrity
            result['backup_fk_check']=foreign
        finally:
            destination.close(); reader.close()
        result['backup_sha256']=sha256(backup.read_bytes())
        before=_data_inventory(db)
        if system['schema_kind']=='uve_index':
            migrate(db,config)
        elif system['schema_kind']=='advisor_outbox':
            _execute_sql(db,(config.pipeline/advisor_policy['discovery_outbox_schema_ref']).read_text(encoding='utf-8'))
        else:
            raise ContractError('unknown_deployment_schema_kind')
        after=_data_inventory(db)
        changed=[name for name,old in before.items() if name!='schema_migrations' and after.get(name)!=old]
        if changed:
            raise ContractError('preexisting_data_changed:'+','.join(changed))
        integrity=[row[0] for row in db.execute('PRAGMA integrity_check')]
        foreign=[list(row) for row in db.execute('PRAGMA foreign_key_check')]
        if integrity!=['ok'] or foreign:
            raise ContractError('upgraded_database_integrity_or_fk_failure')
        db.commit()
        result.update(status='applied',preexisting_data_preserved=True,before=before,after=after,
                      integrity_check=integrity,foreign_key_check=foreign,completed_at=utc_now())
        return result
    except Exception as exc:
        if db.in_transaction:
            db.rollback()
        result.update(status='not_verified',error=str(exc),transaction_rolled_back=True,completed_at=utc_now())
        return result
    finally:
        db.close()


def deploy(config,*,gate_path=None,dry_run=False):
    bundle=contracts(config); policy=config.document(bundle['manifest']['deployment_ref'])
    compat=config.document(policy['compat_policy_ref'])
    backup_root=config.path(config.document(compat['backup_root_ref'])['backup_root_relative_from_lab'])
    advisor=config.document(config.policy('lab_binding_ref')['training_pipeline_relative_from_repo']+'/'+bundle['ingest']['advisor_storage_ref_in_pipeline'])
    if dry_run:
        return {'schema_version':policy['receipt_schema'],'dry_run':True,'systems':policy['systems'],'backup_root':str(backup_root)}
    if gate_path is None:
        raise ContractError('current_deployment_gate_receipt_required')
    from .uve_triage_proof import validate_gate
    gate=validate_gate(config,Path(gate_path).resolve())
    log_root=config.document(config.policy('lab_binding_ref')['training_pipeline_relative_from_repo']+'/'+bundle['ingest']['uve_log_root_ref_in_pipeline'])['log_dir']
    for reference in gate['probe_receipt_refs']:
        receipt=config.document((Path(config.policy('lab_binding_ref')['training_pipeline_relative_from_repo'])/log_root/'probes'/(reference['probe_run_id']+'.json')).as_posix())
        profile=json.loads(Path(receipt['profile_ref']).read_text(encoding='utf-8-sig'))
        if profile.get('acceptance_id') not in policy['required_acceptance_ids'] or profile['project_id']!=policy['verification_project_id']:
            raise ContractError('gate_scope_does_not_authorize_database_upgrade')
    sys.path.insert(0,str(config.pipeline))
    from agent_training.uve.leases import LeaseManager
    active=config.document(policy['active_work_ref']); manager=LeaseManager(active['resource_lock_ref_in_pipeline'])
    work_root=str(resolve_path(policy['systems'][0]['system_id'],root=config.root,purpose='writer').parent)
    token=manager.acquire(active['resource_kind_ref'],work_root,policy['actor_ref'])
    if token is None:
        raise ContractError('database_writer_lease_denied')
    results=[]
    try:
        for system in policy['systems']:
            result=_migrate_one(config,system,backup_root,advisor_policy=advisor)
            results.append(result)
            if result['status']!='applied':
                break
    finally:
        manager.release(active['resource_kind_ref'],work_root,token)
    payload={'schema_version':policy['receipt_schema'],'dry_run':False,'gate_ref':gate['trust_chain_ref'],
        'lease_resource_kind':active['resource_kind_ref'],'writer_quiescence':'SQLite BEGIN IMMEDIATE held during WAL-aware backup and migration',
        'cross_database_atomicity':False,'results':results,'ok':len(results)==len(policy['systems']) and all(row['status']=='applied' for row in results)}
    root=config.path(policy['receipt_root_relative']); root.mkdir(parents=True,exist_ok=True)
    path=root/('deployment-'+uuid.uuid4().hex+'.json')
    path.write_text(json.dumps(payload,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')
    return {**payload,'receipt_path':str(path)}
