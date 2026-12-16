"""Behavioral acceptance of semantic events, graph, receipts and database recovery."""
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def fd_lab(tmp_path):
    from mcp_server.diagnostics.uve_triage_store import load_config
    config_dir=tmp_path/'config'
    config_dir.mkdir()
    for pattern in ('uve_triage*','uve_storage*','uve_fractal_discovery*','lab_uve_*.json','lab_databases*.json','lab_release*.json'):
        for source in (ROOT/'config').glob(pattern):
            if source.is_file():
                shutil.copyfile(source,config_dir/source.name)
    for directory in ('uve_fractal_discovery_adapters','uve_fractal_discovery_hypothesis_generators','uve_fractal_discovery_repair_strategies'):
        shutil.copytree(ROOT/'config'/directory, config_dir/directory)
    shutil.copyfile(ROOT/'config/engine_triage_policy.json',config_dir/'engine_triage_policy.json')
    shutil.copytree(ROOT/'config/uve',config_dir/'uve')
    bindings=json.loads((config_dir/'uve_fractal_discovery_taxonomy_bindings.json').read_text(encoding='utf-8'))
    for binding in bindings['bindings'].values():
        source=ROOT/binding['document_ref']
        target=tmp_path/binding['document_ref']
        if source.is_file():
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,target)
    config=load_config(tmp_path)
    active=config.document(config.policy('storage_lifecycle_ref')['active_work_ref'])
    relative=active['resource_lock_ref_in_pipeline']
    target=config.pipeline/relative
    target.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(ROOT/config.policy('lab_binding_ref')['training_pipeline_relative_from_repo']/relative,target)
    return config



@pytest.fixture
def fd_lab_summary(fd_lab):
    # Only summary/release tests need the live contract's static ownership inputs.
    config_dir=fd_lab.root/'config';tmp_path=fd_lab.root
    # Keep the complete byte-bound ownership inputs in this isolated root.
    # These are source manifests only; canonical databases are never copied or opened.
    contract=json.loads((config_dir/'lab_release_contract.json').read_text(encoding='utf-8'))
    for row in contract['indexed_project_dispositions']:
        if row.get('source_sha256'):
            target=tmp_path/row['source_ref']
            assert target.resolve().is_relative_to(tmp_path.resolve())
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(ROOT/row['source_ref'],target)

    for relative in contract.get('authority_input_hashes',{}):
        target=fd_lab.path(relative);target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(ROOT/relative,target)
    for relative in ('config/uve/uve_gate_manifest.json','config/uve/uve_log_root.json'):
        target=fd_lab.pipeline/relative;target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(ROOT/fd_lab.policy('lab_binding_ref')['training_pipeline_relative_from_repo']/relative,target)
    log=json.loads((fd_lab.pipeline/'config/uve/uve_log_root.json').read_text(encoding='utf-8'))['log_dir']
    (fd_lab.pipeline/log/'probes').mkdir(parents=True,exist_ok=True)
    return fd_lab


def test_m0_closed_contracts_and_database_ownership(fd_lab):
    from mcp_server.diagnostics.uve_fractal_contracts import contracts, ContractError
    spec=contracts(fd_lab)
    assert len(spec['metrics']['definitions']) == 16
    assert spec['summary_policy']['release_contract']['scope']=='whole_lab'
    assert spec['metrics']['definitions'][-1]['supported'] is False
    policy=fd_lab.path(spec['manifest']['emit_policy_ref'])
    bad=json.loads(policy.read_text())
    bad['producers']['engine_session']['event_types'].append('invented_event')
    policy.write_text(json.dumps(bad))
    with pytest.raises(ContractError,match='unknown_producer_capability'):
        contracts(fd_lab)


def test_m0_aware_clock_does_not_invent_source_time():
    from mcp_server.diagnostics.uve_fractal_contracts import instant, ContractError
    with pytest.raises(ContractError,match='timezone_required'):
        instant('2026-12-12T12:00:00')
    assert instant('2026-12-12T13:00:00+01:00') == '2026-12-12T12:00:00+00:00'


def test_m1_upgrade_replay_and_applied_hash_guard(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store
    spec=fd_lab.policy('fractal_discovery_ref')
    migrations=[fd_lab.path(ref) for ref in spec['migration_refs']]
    new={path:path.read_bytes() for path in migrations}
    for path in migrations:
        path.unlink()
    with open_store(fd_lab) as db:
        db.execute("INSERT INTO projects(project_id) VALUES('preserved')")
        before=dict(db.execute('SELECT migration_id,content_sha256 FROM schema_migrations'))
    for path,raw in new.items():
        path.write_bytes(raw)
    with open_store(fd_lab) as db:
        assert db.execute("SELECT 1 FROM projects WHERE project_id='preserved'").fetchone()
        after=dict(db.execute('SELECT migration_id,content_sha256 FROM schema_migrations'))
        assert all(after[key]==value for key,value in before.items())
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    with open_store(fd_lab) as db:
        assert after==dict(db.execute('SELECT migration_id,content_sha256 FROM schema_migrations'))
    migration=migrations[0]
    migration.write_bytes(new[migration]+b'\n-- changed applied bytes\n')
    with pytest.raises(ValueError,match='modified'), open_store(fd_lab):
        pass


def test_m1_explicit_fixture_binding_cannot_fall_through_to_canonical(fd_lab):
    from dataclasses import replace
    spec={**fd_lab.spec,'database_relative_from_lab':'fixture/proof.sqlite'}
    with pytest.raises(ValueError,match='explicit isolated fixture'):
        replace(fd_lab,spec=spec).database
    spec['database_binding']={'kind':'isolated_fixture','root_relative':'fixture'}
    isolated=replace(fd_lab,spec=spec)
    assert isolated.database==fd_lab.root/'fixture/proof.sqlite'
    assert isolated.database_path('reader')==isolated.database
    canonical=fd_lab.database.relative_to(fd_lab.root).as_posix()
    spec={**spec,'database_relative_from_lab':canonical,
          'database_binding':{'kind':'isolated_fixture','root_relative':str(Path(canonical).parent).replace('\\','/')}}
    with pytest.raises(ValueError,match='catalog database'):
        replace(fd_lab,spec=spec).database
    spec={**spec,'database_relative_from_lab':'outside/proof.sqlite'}
    with pytest.raises(ValueError,match='explicit fixture root'):
        replace(fd_lab,spec=spec).database


def test_m1_failed_migration_rolls_back_schema_and_ledger(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store
    with open_store(fd_lab) as db:
        before=list(map(tuple,db.execute('SELECT * FROM schema_migrations')))
    directory=fd_lab.path(fd_lab.spec['migration_dir_ref'])
    next_id=max(int(path.name.split('_')[0]) for path in directory.glob('*.sql'))+1
    broken=directory/(str(next_id).zfill(3)+'_failure_fixture.sql')
    broken.write_text('CREATE TABLE rollback_fixture(value TEXT);\nINSERT INTO nonexistent VALUES(1);\n')
    with pytest.raises(sqlite3.OperationalError),open_store(fd_lab):
        pass
    with open_store(fd_lab,readonly=True) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='rollback_fixture'").fetchone()
        assert before==list(map(tuple,db.execute('SELECT * FROM schema_migrations')))
        with pytest.raises(sqlite3.OperationalError):
            db.execute('CREATE TABLE illegal(value)')


def test_m1_database_probe_does_not_hide_unopenable_results(fd_lab):
    from mcp_server.lab_databases.probes import integrity_smoke
    from mcp_server.lab_databases.resolver import resolve_path
    catalog=fd_lab.document('config/lab_databases_manifest.json')
    row=next(row for row in catalog['systems'] if row.get('wal_expected'))
    path=resolve_path(row['system_id'],root=fd_lab.root,purpose='probe')
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(b'invalid sqlite bytes')
    result=integrity_smoke(fd_lab.root)
    assert result['ok'] is False
    assert any('error' in row for row in result['results'])


class EventCase:
    def __init__(self,config,session='fixture-session',producer='engine_session'):
        from mcp_server.diagnostics.uve_triage_store import stable_id
        self.config=config; self.session=session; self.producer=producer
        self.project=config.document('config/lab_uve_engine_binding.json')['project_id']
        self.at='2026-12-12T12:00:00+00:00'; self.run=stable_id(session,'run'); self.evidence=stable_id(session,'source')
    def event(self,kind,payload,native=None):
        from mcp_server.diagnostics.uve_fractal_events import make_event
        from mcp_server.diagnostics.uve_triage_store import stable_id
        return make_event(self.config,self.producer,native or stable_id(kind,payload),self.project,self.session,kind,payload,self.at)
    def opened(self):
        from mcp_server.diagnostics.uve_triage_store import stable_id
        return self.event('session_opened',{'session_id':self.session,'subject_hash':stable_id('candidate'),
            'config_hash':stable_id('config'),'policy_hash':stable_id('policy'),'environment':'fixture','expected_producers':[self.producer]})
    def node(self,key,parent=None):
        return self.event('node_created',{'node_id':key,'parent_node_id':parent,'question':'Does '+key+' satisfy its scoped assertion?', 'discriminator_ref':'fixture_assertion'})
    def generation(self,key,identity='same-candidate'):
        from mcp_server.diagnostics.uve_triage_store import stable_id
        from mcp_server.diagnostics.uve_fractal_contracts import contracts
        source=contracts(self.config)['emit_policy']['producers'][self.producer]['source_system_id']
        origin=contracts(self.config)['emit_policy']['producers'][self.producer]['candidate_origin']
        return self.event('candidate_generated',{'generation_id':key,'candidate_id':stable_id(self.project,source,'analysis_variant',stable_id(identity),'fixture.v1'),
            'candidate_kind':'analysis_variant','identity_hash':stable_id(identity),'identity_version':'fixture.v1','attempt_id':key,
            'candidate_origin':origin})
    def context(self,db):
        from mcp_server.diagnostics.uve_triage_store import json_text,sha256
        db.execute('INSERT OR IGNORE INTO projects(project_id) VALUES(?)',(self.project,))
        db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?,?,?,NULL)',(self.run,self.project,'triage_session',self.at,self.at,'observed','{}'))
        db.execute('INSERT OR IGNORE INTO evidence_refs VALUES(?,?,?,?,?,?,?,?)',(self.evidence,'lab',self.session+'.json',sha256(b'{}'),'derived','fixture',2,'application/json'))
    def ingest(self,db,events,**kwargs):
        from mcp_server.diagnostics.uve_fractal_events import ingest_events
        return ingest_events(db,self.config,events,self.run,self.evidence,native_project=self.project,**kwargs)


def test_m2_replay_two_attempts_one_candidate_and_collision(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    case=EventCase(fd_lab)
    events=[case.opened(),case.generation('attempt-a'),case.generation('attempt-b')]
    with open_store(fd_lab) as db,transaction(db):
        case.context(db)
        assert case.ingest(db,events)['accepted']==3
        assert case.ingest(db,events)['replayed']==3
        assert db.execute('SELECT COUNT(*) FROM candidate_identities').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM candidate_generations').fetchone()[0]==2
        collision=json.loads(json.dumps(events[-1])); collision['payload']['attempt_id']='different-body'
        result=case.ingest(db,[collision])
        assert result['rejected']==1 and 'idempotency_payload_conflict' in result['reasons'][0]['reason']
        assert db.execute('SELECT COUNT(*) FROM candidate_generations').fetchone()[0]==2


def test_m2_pending_dependency_does_not_ack_and_outer_crash_is_atomic(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    case=EventCase(fd_lab)
    with open_store(fd_lab) as db:
        with pytest.raises(RuntimeError,match='simulated process failure'),transaction(db):
            case.context(db); assert case.ingest(db,[case.opened()])['accepted']==1
            raise RuntimeError('simulated process failure')
        assert db.execute('SELECT COUNT(*) FROM discovery_sessions').fetchone()[0]==0
        with transaction(db):
            case.context(db)
            result=case.ingest(db,[case.opened(),case.node('child','root')],stream_id='source-stream',watermark='export-1')
            assert result['pending']==1
            assert db.execute('SELECT COUNT(*) FROM discovery_source_cursors').fetchone()[0]==0
            assert case.ingest(db,[case.node('root'),case.node('child','root')],stream_id='source-stream',watermark='export-1')['accepted']==2
            assert db.execute('SELECT watermark FROM discovery_source_cursors').fetchone()[0]=='export-1'


def test_m2_graph_cycles_scope_and_append_only(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    case=EventCase(fd_lab)
    with open_store(fd_lab) as db,transaction(db):
        case.context(db); assert case.ingest(db,[case.opened(),case.node('root'),case.node('branch','root'),case.node('sub','branch')])['accepted']==4
        def edge(key,left,right):
            return case.event('edge_created',{'edge_id':key,'from_node_id':left,'to_node_id':right,'edge_kind':'depends_on'})
        assert case.ingest(db,[edge('edge-a','root','sub')])['accepted']==1
        bad=case.ingest(db,[edge('edge-b','sub','root')])
        assert bad['rejected']==1 and bad['reasons'][0]['reason']=='graph_cycle'
        with pytest.raises(sqlite3.IntegrityError,match='append only'):
            db.execute("UPDATE discovery_nodes SET parent_node_id='sub' WHERE node_id='root'")
        other=EventCase(fd_lab,'other-session'); other.context(db); other.ingest(db,[other.opened()])
        assert other.ingest(db,[other.node('outside','root')])['pending']==1


def test_m2_no_confirmation_rejection_or_pruning_from_generic_failures(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    case=EventCase(fd_lab)
    hypothesis=case.event('hypothesis_created',{'hypothesis_id':'hyp-a','node_id':'root','statement':'The tested parser rejects this input','criterion_ref':'specific-parser-check'})
    with open_store(fd_lab) as db,transaction(db):
        case.context(db); case.ingest(db,[case.opened(),case.node('root'),hypothesis])
        for state in ('confirmed','rejected'):
            event=case.event('hypothesis_transition',{'hypothesis_id':'hyp-a','from_state':'proposed','to_state':state,'reason_ref':'failed_probe'})
            assert case.ingest(db,[event])['rejected']==1
        assert case.ingest(db,[{'category':'not_observed'}])['rejected']==1
        assert db.execute('SELECT COUNT(*) FROM branch_pruning_events').fetchone()[0]==0
        assert db.execute('SELECT to_state FROM hypothesis_lifecycle').fetchone()[0]=='proposed'


def test_m2_explicit_prune_lineage_and_coverage_count(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    case=EventCase(fd_lab)
    events=[case.opened(),case.node('root'),case.node('child','root'),case.generation('a'),case.generation('b','variant-b')]
    with open_store(fd_lab) as db,transaction(db):
        case.context(db); assert case.ingest(db,events)['accepted']==len(events)
        lineage=lambda parent,child:case.event('lineage_created',{'parent_generation_id':parent,'child_generation_id':child,'relation_kind':'derived_from'})
        assert case.ingest(db,[lineage('a','b')])['accepted']==1
        assert case.ingest(db,[lineage('b','a')])['rejected']==1
        prune=case.event('branch_pruned',{'node_id':'child','reason_code':'policy_limit','policy_ref':'fixture-budget','uncertainty_ref':'hypothesis_remains_open'})
        assert case.ingest(db,[prune])['accepted']==1
        closed=case.event('coverage_closed',{'expected_events':7,'watermark':'closed','capabilities':['nodes','hypotheses']})
        assert case.ingest(db,[closed])['accepted']==1
        assert db.execute('SELECT COUNT(*) FROM discovery_coverage').fetchone()[0]==1


def test_m3_latest_rejection_is_not_hidden_by_old_approval():
    from mcp_server.diagnostics.uve_fractal_summary import select_current
    rows=[{'scope_key':'assertion-a','freshness':'current','recorded_decision':'approved','attempt_at':'2026-12-12T12:00:00+00:00'},
          {'scope_key':'assertion-a','freshness':'current','recorded_decision':'rejected','attempt_at':'2026-12-12T12:01:00+00:00'}]
    selected,gaps=select_current(rows)
    assert selected[0]['recorded_decision']=='rejected' and not gaps
    rows[-1]['attempt_at']=None
    selected,gaps=select_current(rows)
    assert not selected and gaps[0]['reason']=='attempt_order_not_established'
    rows[0]['freshness']='stale'; rows[1]['freshness']='stale'
    assert not select_current(rows)[0]


def test_m3_acceptance_identity_survives_per_attempt_profile_paths(fd_lab):
    from mcp_server.diagnostics.uve_fractal_summary import _bind_acceptance,select_current
    case=EventCase(fd_lab); rows=[]
    for key in ('attempt-a','attempt-b'):
        path=fd_lab.root/(key+'-profile.json'); path.write_text(json.dumps({'acceptance_id':'same-registered-assertion'}))
        row={'profile_ref':str(path),'project_id':case.project,'environment':'fixture','gate_id':'command_check',
             'target_delivery_binding':None,'freshness':'current','attempt_at':case.at,'evaluation_at':None}
        _bind_acceptance(fd_lab,row); rows.append(row)
    assert rows[0]['scope_key']==rows[1]['scope_key'] and not any(row['release_eligible'] for row in rows)
    from mcp_server.diagnostics.uve_triage_store import sha256
    policy_path=fd_lab.path(fd_lab.policy('fractal_discovery_ref')['summary_policy_ref'])
    policy=json.loads(policy_path.read_text(encoding='utf-8'))
    policy['expected_scope_contracts']=[{'project_id':row['project_id'],'environment':row['environment'],
        'acceptance_id':'same-registered-assertion','gate_id':row['gate_id'],
        'profile_ref':Path(row['profile_ref']).relative_to(fd_lab.root).as_posix(),
        'profile_sha256':sha256(Path(row['profile_ref']).read_bytes())} for row in rows]
    policy_path.write_text(json.dumps(policy),encoding='utf-8')
    for row in rows:_bind_acceptance(fd_lab,row)
    assert all(row['release_eligible'] for row in rows)
    rows[0].update(recorded_decision='approved',evaluation_at='2026-12-12T12:01:00+00:00')
    rows[1].update(recorded_decision='rejected',evaluation_at='2026-12-12T12:02:00+00:00')
    assert select_current(rows)[0][0]['recorded_decision']=='rejected'


def test_m3_gate_fanout_report_and_missing_release_contract(fd_lab_summary,monkeypatch):
    fd_lab=fd_lab_summary
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction,stable_id,json_text,sha256
    import mcp_server.diagnostics.uve_fractal_summary as summary
    case=EventCase(fd_lab)
    gate_id=stable_id('gate-evidence'); probe_ids=['probe-a','probe-b']; documents={}
    fixture_profile=fd_lab.root/'fixture-profile.json'
    fixture_profile.write_text('{}',encoding='utf-8')
    subject={'project_id':case.project,'environment':'fixture','identity_sha256':stable_id('candidate')}
    with open_store(fd_lab) as db,transaction(db):
        case.context(db)
        gate={'trust_chain_ref':'fixture-gate','gate_id':'command_check','decision':'approved','gate_evaluator_ref':'independent-contract',
              'evaluated_at':'2026-12-12T12:01:00Z','subject_identity_sha256':subject['identity_sha256'],'probe_receipt_refs':[{'probe_run_id':key} for key in probe_ids]}
        documents[gate_id]=gate
        db.execute('INSERT INTO evidence_refs VALUES(?,?,?,?,?,?,?,?)',(gate_id,'pipeline','fixture-gate.json',sha256(b'gate'),'authoritative','fixture',4,'application/json'))
        db.execute("INSERT INTO probes VALUES('command_check',NULL,NULL)")
        for key in probe_ids:
            eid=stable_id(key,'evidence')
            db.execute('INSERT INTO evidence_refs VALUES(?,?,?,?,?,?,?,?)',(eid,'pipeline',key+'.json',sha256(key.encode()),'authoritative','fixture',len(key),'application/json'))
            documents[eid]={'probe_run_id':key,'probe':{'probe_id':'command_check'},'subject_identity':subject,'profile_ref':str(fixture_profile),'completed_at':case.at,'toctou':{}}
            db.execute('INSERT INTO probe_results VALUES(?,?,?,?,?,?,?,?,?,?)',(key,case.run,'command_check','not_verified',None,None,eid,subject['identity_sha256'],None,'passed'))
            db.execute('INSERT INTO gate_links VALUES(?,?,?,?,?,?)',(key,gate_id,'command_check','approved',0,case.at))
    calls=[]
    def evidence(db,config,eid):
        row=db.execute('SELECT * FROM evidence_refs WHERE evidence_id=?',(eid,)).fetchone()
        return row,documents[eid]
    monkeypatch.setattr(summary,'evidence_document',evidence)
    monkeypatch.setattr(summary,'_engine_validate',lambda config,gate:calls.append(gate['trust_chain_ref']) or True)
    report=summary.verification_summary(fd_lab,project=case.project)
    assert report['unique_gate_receipts']==1 and report['gate_link_rows']==2
    assert len(calls)==1 and report['scoped_uve_approvals']==1
    assert report['overall_release_readiness']=='not_verified'
    assert report['verified_scopes'][0]['environment']=='fixture'
    assert report['coverage']['denominator']==len(fd_lab.document(fd_lab.policy('fractal_discovery_ref')['summary_policy_ref'])['expected_scope_contracts'])
    assert len(report['discovery_metrics']['metrics'])==16
    assert report['snapshot']['snapshot_id']==report['discovery_metrics']['snapshot']['snapshot_id']
    assert report['open_branches']['value'] is None
    assert report['resolution_state']['verified_repairs']['value'] is None
    monkeypatch.setattr(summary,'_engine_validate',lambda config,gate:False)
    stale=summary.verification_summary(fd_lab,project=case.project)
    assert stale['scoped_uve_approvals']==0
    assert stale['original_gate_history'][0]['recorded_decision']=='approved'
    gate['evaluated_at']='2026-12-12T12:10:00+00:00'
    monkeypatch.setattr(summary,'_engine_validate',lambda config,gate:True)
    before_gate=summary.verification_summary(fd_lab,project=case.project,cutoff='2026-12-12T12:09:00+00:00')
    assert before_gate['unique_gate_receipts']==0 and before_gate['scoped_uve_approvals']==0


def test_m3_unknown_counts_and_validation_budget_are_explicit(fd_lab_summary):
    fd_lab=fd_lab_summary
    from mcp_server.diagnostics.uve_triage_store import open_store
    from mcp_server.diagnostics.uve_fractal_summary import verification_summary
    with open_store(fd_lab):
        pass
    report=verification_summary(fd_lab,validation_limit=0)
    assert report['confirmed_findings'] is None and report['coverage']['denominator']>0
    assert report['overall_release_readiness']=='not_verified'


def test_m4_native_report_export_ingest_and_replay(fd_lab):
    from mcp_server.diagnostics.uve_fractal_producers import enrich_triage_report
    from mcp_server.diagnostics.uve_fractal_events import publish_export
    from mcp_server.diagnostics.uve_triage_ingest import ingest
    from mcp_server.diagnostics.uve_triage_store import open_store,stable_id
    report={'generated_at':'2026-12-12T12:00:00+00:00','lab_findings':[{'code':'physics.binding_mismatch','certainty':'hypothesis','detail':'The tested binding differs from the declared one'}]*2}
    enriched=enrich_triage_report(fd_lab.root,'engine_session',report)
    events=enriched['discovery_events']
    assert len([row for row in events if row['event_type']=='hypothesis_created'])==1
    path=publish_export(fd_lab,events,'fixture-stream',stable_id(events))
    assert publish_export(fd_lab,events,'fixture-stream',stable_id(events))==path
    first=ingest(fd_lab,batch_label='fixture-export',source_types=['native_fractal_discovery_export'],selected_paths=[str(path)])
    assert first['integrity_check_ok'],first
    second=ingest(fd_lab,batch_label='fixture-replay',source_types=['native_fractal_discovery_export'],selected_paths=[str(path)])
    assert second['integrity_check_ok'] and second['indexed']==0
    with open_store(fd_lab,readonly=True) as db:
        assert db.execute('SELECT COUNT(*) FROM hypotheses').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM discovery_nodes').fetchone()[0]==2
        assert db.execute('SELECT COUNT(*) FROM candidate_generations').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM discovery_source_cursors').fetchone()[0]==1


def test_curriculum_native_discovery_preserves_unresolved_recursive_questions(fd_lab):
    from mcp_server.diagnostics.uve_fractal_producers import enrich_triage_report

    report = {
        "generated_at": "2026-12-12T12:00:00+00:00", "run_id": "fixture-curriculum",
        "diagnostic_coverage_complete": False,
        "curriculum_diagnostics": [{
            "code": "handoff", "subquestions": [{
                "code": "state", "subquestions": [{"code": "tem_lineage", "certainty": "hypothesis"}],
            }],
        }],
    }
    enrich_triage_report(fd_lab.root, "training_curriculum", report)
    assert report["discovery_emit_gaps"] == ["producer_coverage_incomplete"]
    events = report["discovery_events"]
    nodes = [event["payload"] for event in events if event["event_type"] == "node_created"]
    assert len(nodes) == 4
    assert nodes[-1]["parent_node_id"] == nodes[-2]["node_id"]
    assert any(event["event_type"] == "hypothesis_created" for event in events)
    assert not any(event["event_type"] == "coverage_closed" for event in events)


def test_m4_advisor_generation_and_outbox_share_commit(fd_lab):
    from mcp_server.diagnostics.uve_evolution_store import open_store,upsert_proposal
    from mcp_server.diagnostics.uve_triage_store import stable_id
    original=ROOT/fd_lab.policy('lab_binding_ref')['training_pipeline_relative_from_repo']
    policy_ref='config/uve/uve_evolution_storage_policy.json'
    policy=json.loads((original/policy_ref).read_text())
    for ref in (policy_ref,policy['schema_sql_ref'],policy['discovery_outbox_schema_ref']):
        target=fd_lab.pipeline/ref; target.parent.mkdir(parents=True,exist_ok=True); shutil.copyfile(original/ref,target)
    case=EventCase(fd_lab)
    record={'proposal_id':'fixture-proposal','parent_scenario':'fixture-scenario','strategy_id':'fixture-strategy','status':'proposed',
        'proposal_outcome':'proposed','gap_confidence':'suspected','generation':1,'variant_id':'fixture-variant','project_id':case.project,'created_at':case.at}
    conn,_=open_store(fd_lab.root,fd_lab.pipeline)
    try:
        assert upsert_proposal(conn,record,discovery_config=fd_lab)
        assert conn.execute('SELECT COUNT(*) FROM discovery_outbox').fetchone()[0]==3
        conn.rollback()
        assert conn.execute('SELECT COUNT(*) FROM proposals').fetchone()[0]==0
        assert conn.execute('SELECT COUNT(*) FROM discovery_outbox').fetchone()[0]==0
        assert upsert_proposal(conn,record,discovery_config=fd_lab)
        conn.commit()
        assert not upsert_proposal(conn,record,discovery_config=fd_lab)
        changed={**record,'status':'accepted'}
        assert upsert_proposal(conn,changed,transition=True,discovery_config=fd_lab)
        conn.commit()
        rows=[json.loads(row[0]) for row in conn.execute('SELECT envelope_json FROM discovery_outbox ORDER BY rowid')]
        assert len(rows)==3 and sum(row['event_type']=='candidate_generated' for row in rows)==1
        assert next(row for row in rows if row['event_type']=='candidate_generated')['payload']['candidate_kind']=='expansion_proposal'
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            conn.execute("UPDATE discovery_outbox SET payload_sha256='different'")
    finally:
        conn.close()


def test_m4_reconciliation_keeps_distinct_universes_visible(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    from mcp_server.diagnostics.uve_fractal_producers import advisor_reconciliation
    case=EventCase(fd_lab)
    with open_store(fd_lab) as db,transaction(db):
        case.context(db)
        db.execute('INSERT INTO proposals VALUES(?,?,?,?,?,?,?,?,?)',('historical-only','scenario','strategy','proposed','proposed',None,'{}',case.at,case.evidence))
        report=advisor_reconciliation(db,[{'proposal_id':'source-only','record_json':'{}'}],source_watermark='fixture-capture',source_system_id='fixture-advisor-namespace')
        assert report['source_system_id']=='fixture-advisor-namespace'
        assert report['cutover_ready'] is False
        assert report['source_only']==['source-only']
        assert report['index_only'][0]['proposal_id']=='historical-only'
        assert db.execute('SELECT COUNT(*) FROM proposals').fetchone()[0]==1


def _golden_capabilities(config):
    path=config.path(config.policy('fractal_discovery_ref')['emit_policy_ref'])
    policy=json.loads(path.read_text())
    capabilities=['nodes','hypotheses','candidates','lineage','resolution','cross_project']
    policy['producers']['engine_session']['capabilities']=capabilities
    path.write_text(json.dumps(policy),encoding='utf-8')
    return capabilities


def test_m5_hand_counted_forest_lifecycle_replay_and_unknown_emergence(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction,stable_id
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    capabilities=_golden_capabilities(fd_lab); case=EventCase(fd_lab)
    events=[case.opened(),case.node('root'),case.node('branch','root'),case.node('sub','branch'),case.node('alternative','root'),
            case.generation('a'),case.generation('b'),case.generation('c','different-candidate')]
    events.append(case.event('edge_created',{'edge_id':'shared','from_node_id':'alternative','to_node_id':'sub','edge_kind':'shared_evidence'}))
    for key,node in [('h-a','branch'),('h-b','sub')]:
        events.append(case.event('hypothesis_created',{'hypothesis_id':key,'node_id':node,'statement':'fixture scoped statement '+key,'criterion_ref':'fixture-discriminator'}))
    events.append(case.event('hypothesis_transition',{'hypothesis_id':'h-a','from_state':'proposed','to_state':'rejected','reason_ref':'explicit-falsification',
        'falsification':{'criterion_ref':'fixture-discriminator','evidence_ids':[case.evidence],'check_ref':'fixture-check','result':'falsified'}}))
    events.append(case.event('hypothesis_transition',{'hypothesis_id':'h-a','from_state':'rejected','to_state':'investigating','reason_ref':'new-contradicting-evidence'}))
    events.append(case.event('branch_pruned',{'node_id':'branch','reason_code':'policy_limit','policy_ref':'fixture-budget','uncertainty_ref':'not_falsified'}))
    events.append(case.event('coverage_closed',{'expected_events':len(events),'watermark':stable_id(events),'capabilities':capabilities}))
    with open_store(fd_lab) as db,transaction(db):
        case.context(db); result=case.ingest(db,events)
        assert result['accepted']==len(events),result
        assert case.ingest(db,events)['replayed']==len(events)
    report=native_metrics(fd_lab,session_id=case.session)
    observed={key:row['value'] for key,row in report['metrics'].items()}
    assert observed=={'generated_candidates':3,'unique_candidates':2,'discovery_branches':2,'sub_branches':1,'max_discovery_depth':2,
        'generated_hypotheses':2,'confirmed_hypotheses':0,'rejected_hypotheses':0,'unique_findings':0,'failure_modes':0,
        'repair_candidates':0,'verified_repairs':0,'pruned_branches':1,'open_branches':2,'cross_project_discoveries':0,'emergent_discoveries':None},report
    assert report['metrics']['emergent_discoveries']['coverage_state']=='unsupported'
    assert report['collection_status']=='complete_for_declared_supported_metrics'


def test_m5_zero_is_distinct_from_missing_instrumentation(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction,stable_id
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    capabilities=_golden_capabilities(fd_lab); case=EventCase(fd_lab,'empty-session')
    with open_store(fd_lab) as db,transaction(db):
        case.context(db); assert case.ingest(db,[case.opened()])['accepted']==1
    partial=native_metrics(fd_lab,session_id=case.session)['metrics']['generated_candidates']
    assert partial['value'] is None and partial['observed_value']==0 and partial['coverage_state']=='partial'
    with open_store(fd_lab) as db,transaction(db):
        assert case.ingest(db,[case.event('coverage_closed',{'expected_events':1,'watermark':'complete-empty','capabilities':capabilities})])['accepted']==1
    zero=native_metrics(fd_lab,session_id=case.session)['metrics']['generated_candidates']
    assert zero['value']==0 and zero['coverage_state']=='complete'
    assert native_metrics(fd_lab)['metrics']['generated_candidates']['value'] is None


def test_m5_missing_native_view_never_falls_back_to_proxy(fd_lab,capsys):
    from mcp_server.diagnostics.uve_triage_store import open_store
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    from scripts.debug.collect_uve_discovery_metrics import main
    with open_store(fd_lab) as db:
        db.execute('DROP VIEW v_fd_generated_candidates')
    assert main(['--mode','native'],lab_root=fd_lab.root)==2
    payload=json.loads(capsys.readouterr().out)
    assert payload['mode']=='native' and 'generated_candidates' in payload['required_view_failures']
    assert 'metrics_proxy' not in payload
    assert main(['--mode','compare'],lab_root=fd_lab.root)==2
    payload=json.loads(capsys.readouterr().out)
    assert payload['proxy']['mode']=='proxy' and payload['native']['mode']=='native'


def test_m5_window_and_query_values_are_bound(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    case=EventCase(fd_lab)
    with open_store(fd_lab) as db,transaction(db):
        case.context(db); case.ingest(db,[case.opened(),case.generation('a')])
    report=native_metrics(fd_lab,project="' OR 1=1 --",session_id=case.session)
    assert report['metrics']['generated_candidates']['observed_value']==0
    with pytest.raises(ContractError,match='capture_window'):
        native_metrics(fd_lab,start='2026-12-13T00:00:00Z',end='2026-12-12T00:00:00Z')


def test_m5_environment_and_equivalent_timezone_cutoffs(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    case=EventCase(fd_lab);opened=case.opened()
    with open_store(fd_lab) as db,transaction(db):
        case.context(db);case.ingest(db,[opened,case.generation('a')])
        db.execute('''INSERT INTO findings(finding_id,run_id,diagnostic_code,severity,certainty,finding_fingerprint,first_seen_at,last_seen_at,status,detail_json)
                      VALUES(?,?,?,?,?,?,?,?,?,?)''',('timezone-finding',case.run,'fixture-code','warning','observed','timezone-fingerprint',
                        '2026-12-12T13:00:00+01:00','2026-12-12T13:00:00+01:00','investigating','{}'))
    metric=native_metrics(fd_lab,start='2026-12-12T11:59:00Z',end='2026-12-12T12:01:00Z')['metrics']['unique_findings']
    assert metric['value']==1
    assert native_metrics(fd_lab,end='2026-12-12T12:00:00Z')['metrics']['unique_findings']['value']==0
    own=native_metrics(fd_lab,environment=opened['payload']['environment'])
    assert own['metrics']['generated_candidates']['observed_value']==1
    assert own['metrics']['unique_findings']['coverage_state']=='unsupported'
    other=native_metrics(fd_lab,environment='different-environment')
    assert other['metrics']['generated_candidates']['observed_value']==0


def test_m6_locked_backup_upgrade_preserves_preexisting_bytes(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store
    from mcp_server.diagnostics.uve_fractal_deploy import _migrate_one
    telemetry=fd_lab.policy('fractal_discovery_ref')
    migrations={fd_lab.path(ref):fd_lab.path(ref).read_bytes() for ref in telemetry['migration_refs']}
    for path in migrations: path.unlink()
    with open_store(fd_lab) as db:
        db.execute("INSERT INTO projects(project_id) VALUES('preserve-this-row')")
    for path,raw in migrations.items(): path.write_bytes(raw)
    result=_migrate_one(fd_lab,{'system_id':fd_lab.spec['lab_databases_system_id'],'schema_kind':'uve_index'},
                        fd_lab.root/'backup-fixture',advisor_policy={})
    assert result['status']=='applied',result
    assert result['preexisting_data_preserved'] is True and result['backup_integrity_check']==['ok']
    with sqlite3.connect(Path(result['backup']).as_uri()+'?mode=ro',uri=True) as db:
        assert db.execute("SELECT 1 FROM projects WHERE project_id='preserve-this-row'").fetchone()
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_sessions'").fetchone()
    with open_store(fd_lab,readonly=True) as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='discovery_sessions'").fetchone()
        assert db.execute("SELECT 1 FROM projects WHERE project_id='preserve-this-row'").fetchone()


def test_m6_deployment_rolls_back_if_an_upgrade_changes_old_rows(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store
    from mcp_server.diagnostics.uve_fractal_deploy import _migrate_one
    with open_store(fd_lab) as db:
        db.execute("INSERT INTO projects(project_id,active) VALUES('must-remain-active',1)")
    directory=fd_lab.path(fd_lab.spec['migration_dir_ref'])
    next_id=max(int(path.name.split('_')[0]) for path in directory.glob('*.sql'))+1
    (directory/(str(next_id).zfill(3)+'_bad_fixture.sql')).write_text("CREATE TABLE canary(value TEXT);\nUPDATE projects SET active=0;\n")
    result=_migrate_one(fd_lab,{'system_id':fd_lab.spec['lab_databases_system_id'],'schema_kind':'uve_index'},
                        fd_lab.root/'backup-fixture',advisor_policy={})
    assert result['status']=='not_verified' and result['transaction_rolled_back']
    assert result['error'].startswith('preexisting_data_changed')
    with open_store(fd_lab,readonly=True) as db:
        assert db.execute("SELECT active FROM projects WHERE project_id='must-remain-active'").fetchone()[0]==1
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='canary'").fetchone()


@pytest.fixture
def actual_semantic_gate(fd_lab):
    """Real byte-bound command probe and configured independent UVE gate, not a mock."""
    import os,subprocess,sys
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction,stable_id,sha256,utc_now
    from mcp_server.diagnostics.uve_fractal_contracts import contracts
    config=fd_lab; case=EventCase(config)
    actual_pipeline=ROOT/config.policy('lab_binding_ref')['training_pipeline_relative_from_repo']
    shutil.copytree(actual_pipeline/'config',config.pipeline/'config',dirs_exist_ok=True)
    shutil.copytree(actual_pipeline/'agent_training',config.pipeline/'agent_training',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    candidate=config.root/'semantic-candidate.json'; candidate.write_text(json.dumps({'scoped_assertion':'expected'}))
    command=config.root/'semantic-command.json'; profile=config.root/'semantic-profile.json'
    verification=config.document(config.policy('fractal_discovery_ref')['verification_ref'])
    token='SCOPED_CANDIDATE_ASSERTION_OK'
    command.write_text(json.dumps({'schema_version':'uve_command_probe.v1','argv':['{python}','-B','-c',
        'import json;from pathlib import Path;v=json.loads(Path("semantic-candidate.json").read_text());assert v["scoped_assertion"]=="expected";print("'+token+'")'],
        'timeout_seconds':verification['timeout_seconds'],'expected_returncode':0,'expected_stdout':token}))
    profile.write_text(json.dumps({'schema_version':'uve_project_profile.v1','project_id':case.project,'environment':'fixture',
        'project_root_ref':verification['project_root_ref'],'identity':{'watch_globs':['semantic-candidate.json'],'ignore_globs':[]},
        'command_probe_refs':{'command_check':str(command)},'sync_issues_on_failure':False}))
    binding=config.policy('lab_binding_ref'); env={**os.environ,binding['lab_root_env_key']:str(config.root),'PYTHONPATH':str(config.pipeline),'PYTHONDONTWRITEBYTECODE':'1'}
    def run(*arguments):
        process=subprocess.run([sys.executable,'-B','-m','agent_training.uve.cli',*arguments],cwd=config.pipeline,env=env,capture_output=True,encoding='utf-8')
        assert process.returncode==0,(process.stdout,process.stderr)
        return json.loads(process.stdout)
    probe=run('probe','run','--profile',str(profile),'--probe','command_check','--repair-actor-ref',verification['actor_ref'])
    gate=run('gate','evaluate','--gate',verification['gate_id'],'--probe-run-id',probe['probe_run_id'],
             '--repair-actor-ref',verification['actor_ref'],'--evaluator-ref',binding['default_gate_evaluator_ref'])
    case.at=utc_now()
    logroot=json.loads((config.pipeline/'config/uve/uve_log_root.json').read_text())['log_dir']
    gate_eid=stable_id('semantic-gate'); probe_eid=stable_id('semantic-probe')
    with open_store(config) as db,transaction(db):
        case.context(db)
        for eid,relative in [(gate_eid,Path(logroot)/'gates'/(gate['trust_chain_ref']+'.json')),(probe_eid,Path(logroot)/'probes'/(probe['probe_run_id']+'.json'))]:
            raw=(config.pipeline/relative).read_bytes()
            db.execute('INSERT INTO evidence_refs VALUES(?,?,?,?,?,?,?,?)',(eid,'pipeline',relative.as_posix(),sha256(raw),'authoritative','fixture',len(raw),'application/json'))
        db.execute("INSERT INTO probes VALUES('command_check',?,?)",(str(profile),gate['manifest_bundle_sha256']))
        db.execute('INSERT INTO probe_results VALUES(?,?,?,?,?,?,?,?,?,?)',(probe['probe_run_id'],case.run,'command_check','not_verified',None,None,probe_eid,probe['subject_identity']['identity_sha256'],None,'passed'))
        db.execute('INSERT INTO gate_links VALUES(?,?,?,?,?,?)',(probe['probe_run_id'],gate_eid,gate['gate_id'],'approved',1,case.at))
        db.execute("UPDATE probe_results SET outcome='pass',gate_receipt_ref=? WHERE probe_run_id=?",(gate_eid,probe['probe_run_id']))
    policy_path=config.path(config.policy('fractal_discovery_ref')['summary_policy_ref']); policy=json.loads(policy_path.read_text())
    for kind in ('hypothesis_confirmation','repair_resolution'):
        policy['claim_contracts'][kind]={'claim_kind':kind,'project_id':case.project,'gate_id':gate['gate_id'],'profile_ref':str(profile),
            'probe_id':'command_check','required_observations':{'stdout':token+os.linesep},'require_witness':False}
    statement='The candidate bytes satisfy the registered scoped assertion'
    policy['claim_contracts']['hypothesis_confirmation'].update(criterion_ref='hypothesis_confirmation',hypothesis_statement=statement)
    policy_path.write_text(json.dumps(policy),encoding='utf-8')
    proof={'contract_ref':'hypothesis_confirmation','gate_receipt_ref':gate_eid,'probe_run_id':probe['probe_run_id'],
           'candidate_hash':probe['subject_identity']['identity_sha256'],
           'candidate_id':stable_id(probe['subject_identity']['identity_sha256'],'bound-candidate')}
    return {'config':config,'case':case,'probe':probe,'gate':gate,'proof':proof,'candidate':candidate,'token':token,'profile':profile,'statement':statement}


def test_m6_real_confirmation_then_changed_candidate_loses_current_authority(actual_semantic_gate):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction,stable_id
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    data=actual_semantic_gate; config=data['config']; case=data['case']; capabilities=_golden_capabilities(config)
    opened=case.opened(); opened['payload']['subject_hash']=data['proof']['candidate_hash']
    hypothesis=case.event('hypothesis_created',{'hypothesis_id':'semantic-hypothesis','node_id':'root',
        'statement':data['statement'],'criterion_ref':'hypothesis_confirmation'})
    confirmed=case.event('hypothesis_transition',{'hypothesis_id':'semantic-hypothesis','from_state':'proposed','to_state':'confirmed',
        'reason_ref':'registered_byte_assertion','proof':data['proof'],'candidate_id':data['proof']['candidate_id']})
    with open_store(config) as db,transaction(db):
        result=case.ingest(db,[opened,case.node('root'),hypothesis,confirmed])
        assert result['accepted']==4,result
        closed=case.event('coverage_closed',{'expected_events':4,'watermark':'confirmed-capture','capabilities':capabilities})
        assert case.ingest(db,[closed])['accepted']==1
    assert native_metrics(config,session_id=case.session)['metrics']['confirmed_hypotheses']['value']==1
    data['candidate'].write_text(json.dumps({'scoped_assertion':'changed'}))
    metric=native_metrics(config,session_id=case.session)['metrics']['confirmed_hypotheses']
    assert metric['value'] is None and any(reason.startswith('claim_not_current:') for reason in metric['reason_refs'])


def test_m6_valid_proof_cannot_confirm_a_different_statement(actual_semantic_gate):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    data=actual_semantic_gate; case=data['case']; config=data['config']
    opened=case.opened(); opened['payload']['subject_hash']=data['proof']['candidate_hash']
    unrelated=case.event('hypothesis_created',{'hypothesis_id':'unrelated','node_id':'root',
        'statement':'An unrelated causal interpretation','criterion_ref':'hypothesis_confirmation'})
    confirmation=case.event('hypothesis_transition',{'hypothesis_id':'unrelated','from_state':'proposed','to_state':'confirmed',
        'reason_ref':'unrelated','proof':data['proof'],'candidate_id':data['proof']['candidate_id']})
    with open_store(config) as db,transaction(db):
        assert case.ingest(db,[opened,case.node('root'),unrelated])['accepted']==3
        result=case.ingest(db,[confirmation])
        assert result['rejected']==1 and 'statement_or_criterion' in result['reasons'][0]['reason']


def test_m6_proof_cannot_retroactively_confirm_before_its_execution(actual_semantic_gate):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    from mcp_server.diagnostics.uve_fractal_contracts import instant
    data=actual_semantic_gate; case=data['case']; config=data['config']
    assert instant(data['probe']['started_at'])<=instant(data['probe']['completed_at'])<=instant(data['gate']['evaluated_at'])
    case.at=data['probe']['started_at']
    opened=case.opened(); opened['payload']['subject_hash']=data['proof']['candidate_hash']
    hypothesis=case.event('hypothesis_created',{'hypothesis_id':'backdated','node_id':'root',
        'statement':data['statement'],'criterion_ref':'hypothesis_confirmation'})
    confirmation=case.event('hypothesis_transition',{'hypothesis_id':'backdated','from_state':'proposed','to_state':'confirmed',
        'reason_ref':'backdated-claim','proof':data['proof'],'candidate_id':data['proof']['candidate_id']})
    with open_store(config) as db,transaction(db):
        assert case.ingest(db,[opened,case.node('root'),hypothesis])['accepted']==3
        result=case.ingest(db,[confirmation])
        assert result['rejected']==1 and 'proof_after_claim_capture' in result['reasons'][0]['reason']


def test_m6_one_native_attempt_cannot_be_counted_as_two_generations(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction
    case=EventCase(fd_lab)
    first=case.generation('source-attempt')
    duplicate=case.generation('different-generation-id'); duplicate['payload']['attempt_id']='source-attempt'
    bad_version=case.generation('unknown-version'); bad_version['producer_version']='unregistered'
    with open_store(fd_lab) as db,transaction(db):
        case.context(db); assert case.ingest(db,[case.opened(),first])['accepted']==2
        result=case.ingest(db,[duplicate,bad_version])
        assert result['rejected']==2
        assert db.execute('SELECT COUNT(*) FROM candidate_generations').fetchone()[0]==1


def test_m6_repair_requires_fingerprint_contract_and_exact_candidate(actual_semantic_gate):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction,stable_id
    from mcp_server.diagnostics.uve_fractal_contracts import contracts
    data=actual_semantic_gate; config=data['config']; case=data['case']; opened=case.opened(); opened['payload']['subject_hash']=data['proof']['candidate_hash']
    source=contracts(config)['emit_policy']['producers'][case.producer]['source_system_id']
    candidate=stable_id(case.project,source,'repair',data['proof']['candidate_hash'],'uve_subject_identity.v1')
    origin=contracts(config)['emit_policy']['producers'][case.producer]['candidate_origin']
    generation=case.event('candidate_generated',{'generation_id':'repair-generation','candidate_id':candidate,'candidate_kind':'repair',
        'identity_hash':data['proof']['candidate_hash'],'identity_version':'uve_subject_identity.v1','attempt_id':'repair-attempt',
        'candidate_origin':origin,'finding_fingerprint':'fixture-finding','repair_claim_ref':'repair_resolution'})
    proof={**data['proof'],'contract_ref':'repair_resolution'}
    verified=case.event('repair_verified',{'candidate_id':candidate,'finding_fingerprint':'fixture-finding','proof':proof})
    with open_store(config) as db,transaction(db):
        db.execute('INSERT INTO findings VALUES(?,?,?,?,?,?,?,?,?,?,?)',('finding',case.run,'FIXTURE_BYTE_ASSERTION','error','observed','fixture-finding',case.at,case.at,'investigating',None,'{}'))
        assert case.ingest(db,[opened,generation])['accepted']==2
        assert case.ingest(db,[verified])['rejected']==1
    proof_path=config.path(config.spec['proof_ref']); rules=json.loads(proof_path.read_text())
    rules['resolution_contracts'].append({'project_id':case.project,'gate_id':data['gate']['gate_id'],'probe_ref':'command_check',
        'profile_ref':str(data['profile']),'required_stdout_lines':[data['token']],'fingerprint':'fixture-finding','diagnostic_code':'FIXTURE_BYTE_ASSERTION'})
    proof_path.write_text(json.dumps(rules))
    with open_store(config) as db,transaction(db):
        result=case.ingest(db,[verified]); assert result['accepted']==1,result
        assert db.execute('SELECT COUNT(*) FROM resolution_links').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM discovery_resolution_links').fetchone()[0]==1
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            db.execute("UPDATE resolution_links SET finding_fingerprint='different'")


def test_m7_legacy_hypotheses_do_not_create_synthetic_native_events(fd_lab):
    from mcp_server.diagnostics.uve_fractal_backfill import backfill
    source=fd_lab.root/'logs/debug/legacy-report.json'; source.parent.mkdir(parents=True)
    original=json.dumps({'project_id':'ailab_engine','lab_findings':[{'certainty':'hypothesis','code':'old-code'}],'run_links':[{'parent':'old-run'}]}).encode()
    source.write_bytes(original)
    report=backfill(fd_lab,[source])
    assert report['ok'] is False and 'source_has_no_native_discovery_structure' in report['sources'][0]['gap_refs'][0]
    assert source.read_bytes()==original and not fd_lab.database.exists()


def test_m7_hash_bound_replay_keeps_times_ids_and_origins_separate(fd_lab):
    from mcp_server.diagnostics.uve_fractal_backfill import backfill
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    from mcp_server.diagnostics.uve_triage_store import open_store,sha256,stable_id
    capabilities=_golden_capabilities(fd_lab); case=EventCase(fd_lab,'historical-session')
    events=[case.opened(),case.generation('historical-generation')]
    events.append(case.event('coverage_closed',{'expected_events':len(events),'watermark':stable_id(events),'capabilities':capabilities}))
    for event in events:
        event['maturity']='historical_reconstructed'
    source=fd_lab.root/'data/historical-semantic-source.json'; source.parent.mkdir(parents=True)
    raw=json.dumps({'project_id':case.project,'discovery_events':events}).encode(); source.write_bytes(raw)
    digest=sha256(raw)
    dry=backfill(fd_lab,[source])
    assert dry['ok'] and dry['dry_run'] and not fd_lab.database.exists()
    first=backfill(fd_lab,[source],expected_hashes=[digest],apply=True)
    assert first['ok'],first
    second=backfill(fd_lab,[source],expected_hashes=[digest],apply=True)
    assert second['ok'] and second['sources'][0]['ingest']['indexed']==0
    historical=native_metrics(fd_lab,session_id=case.session,origin='historical_reconstructed')['metrics']['generated_candidates']
    native=native_metrics(fd_lab,session_id=case.session,origin='native')['metrics']['generated_candidates']
    assert historical['value']==1 and historical['maturity']=='historical_reconstructed'
    assert native['observed_value']==0 and native['value'] is None
    with open_store(fd_lab,readonly=True) as db:
        assert db.execute('SELECT COUNT(*) FROM candidate_generations').fetchone()[0]==1
        stored=json.loads(db.execute('SELECT payload_json FROM events WHERE event_id=?',(events[1]['event_id'],)).fetchone()[0])
        assert stored==events[1]
    assert source.read_bytes()==raw
    source.write_bytes(raw+b'\n')
    changed=backfill(fd_lab,[source],expected_hashes=[digest],apply=True)
    assert not changed['ok'] and 'historical_source_hash_changed' in changed['sources'][0]['gap_refs']


def test_m7_explicit_apply_requires_reviewed_hash_and_allowed_source_root(fd_lab):
    from mcp_server.diagnostics.uve_fractal_backfill import backfill
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    from scripts.debug.backfill_fractal_discovery import main
    source=fd_lab.root/'outside-evidence-roots.json'; source.write_text('{}')
    report=backfill(fd_lab,[source])
    assert not report['ok'] and 'source_outside_registered_evidence_roots' in report['sources'][0]['gap_refs']
    with pytest.raises(ContractError,match='reviewed_source_hash'):
        backfill(fd_lab,[source],apply=True)
    with pytest.raises(SystemExit) as result:
        main(['--apply','--source',str(source)])
    assert result.value.code==2



def _m8_release_case(config):
    from mcp_server.diagnostics.uve_triage_store import sha256
    def write(relative,value):
        path=config.path(relative);path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(value),encoding='utf-8');return relative
    project='release-fixture-project'
    write('config/release-registry.json',{'projects':[{'project_id':project}]})
    selector={'project_id':project,'environment':'development','profile_ref':'fixed-original-profile','gate_id':'original-domain-gate'}
    contract={'schema_version':'lab_release_contract.v1','scope':'whole_lab','release_id':'test-release',
        'project_registry_ref':'config/release-registry.json','candidate_ref':'data/release-candidate.json',
        'semantic_review_policy_ref':'config/test-semantic-policy.json',
        'project_coverage':[{'project_id':project,'roots_relative':['app'],'source_ref':'config/release-registry.json'}],
        'requirements':[{'requirement_id':'verify','owner_project_id':project,'role':'verification','kind':'uve_profile_gate','evidence_class':'runtime','selector':selector},
                        {'requirement_id':'deliver','owner_project_id':project,'role':'runtime_and_delivery','kind':'bound_delivery','runtime_requirement_id':'verify','source_ref':'config/release-registry.json'}],
        'indexed_project_dispositions':[{'project_id':project,'disposition':'included','owner_project_id':project,'source_ref':'config/release-registry.json'}]}
    reference=write('config/test-release.json',contract)
    record={**selector,'original_gate_id':'gate-a','freshness':'current','recorded_decision':'approved',
            'attempt_at':'2026-12-12T12:00:00+00:00','evaluation_at':'2026-12-12T12:01:00+00:00',
            'target_delivery_binding':'sha256:real-delivery-binding','subject_identity_hash':'sha256:bound-candidate'}
    artifact=config.path('app/release.bin');artifact.parent.mkdir();artifact.write_bytes(b'actual release fixture')
    candidate={'release_id':contract['release_id'],'components':[{'project_id':project,'gate_receipt_id':'gate-a',
                'delivery_binding_sha256':record['target_delivery_binding'],'subject_identity_sha256':record['subject_identity_hash'],
                'artifacts':[{'relative':'app/release.bin','sha256':sha256(artifact.read_bytes())}]}]}
    record['runtime_artifacts']=candidate['components'][0]['artifacts']
    contract['requirements'].append({'requirement_id':'semantic','owner_project_id':project,'role':'semantic_review','kind':'semantic_review'})
    write(reference,contract)
    write('review/plan.json',{'scope':'synthetic unit-test review input'})
    write('review/authorization.json',{'scope':'unit-test delegation'})
    write('review/assignment.json',{'reviewer_task':'reviewer','implementer_task':'implementer','authorization_ref':'review/authorization.json','assigned_at':'2026-12-12T12:00:00Z'})
    raw={'schema_version':'lab_semantic_review.v1','reviewer_task':'reviewer','implementer_task':'implementer','authorization_ref':'review/authorization.json','completed_at':'2026-12-12T12:05:00Z','heuristic_only':False,'verdict':'approved','criteria':{'intent':'approved'},'input_hashes':{'review/plan.json':sha256(config.path('review/plan.json').read_bytes())},'unresolved_blocking_findings':[]}
    write('review/original.json',raw)
    write('review/receipt.json',{**raw,'raw_review_ref':'review/original.json','raw_review_sha256':sha256(config.path('review/original.json').read_bytes())})
    write(contract['semantic_review_policy_ref'],{'assignment_ref':'review/assignment.json','receipt_ref':'review/receipt.json','required_criteria':['intent'],'input_refs':['review/plan.json']})
    return write,reference,contract,record,candidate


def test_m8_later_uncertainty_blocks_old_approval():
    from mcp_server.diagnostics.uve_fractal_summary import select_current
    old={'scope_key':'same','freshness':'current','recorded_decision':'approved','attempt_at':'2026-12-12T12:00:00+00:00','evaluation_at':'2026-12-12T12:01:00+00:00'}
    later={**old,'freshness':'not_verified','recorded_decision':'not_verified','attempt_at':'2026-12-12T12:02:00+00:00'}
    selected,gaps=select_current([old,later])
    assert selected==[] and gaps[0]['reason']=='no_current_compatible_receipt'


def test_m8_whole_lab_requires_runtime_artifact_and_all_projects(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import evaluate_release,load_release_contract
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    end='2026-12-12T13:00:00Z'
    absent=evaluate_release(fd_lab,ref,[record],end)
    assert absent['status']=='not_verified' and absent['requirements'][1]['status']=='not_verified'
    write(contract['candidate_ref'],candidate)
    accepted=evaluate_release(fd_lab,ref,[record],end,observed_projects=[record['project_id']])
    assert accepted['status']=='approved' and accepted['approved_count']==3
    unknown=evaluate_release(fd_lab,ref,[record],end,observed_projects=['unclassified-observed-project'])
    assert unknown['status']=='not_verified' and unknown['unclassified_projects']==['unclassified-observed-project']
    fd_lab.path('app/release.bin').write_bytes(b'changed after approval')
    assert evaluate_release(fd_lab,ref,[record],end)['status']=='not_verified'
    write(contract['project_registry_ref'],{'projects':[{'project_id':record['project_id']},{'project_id':'missing-owner'}]})
    with pytest.raises(ContractError,match='denominator_incomplete'):load_release_contract(fd_lab,ref)


def test_m8_fixture_latest_and_gate_cutoff_cannot_bypass_release(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import evaluate_release
    write,ref,contract,record,candidate=_m8_release_case(fd_lab);write(contract['candidate_ref'],candidate)
    end='2026-12-12T13:00:00Z'
    late={**record,'original_gate_id':'gate-new','attempt_at':'2026-12-12T12:02:00+00:00','freshness':'not_verified','recorded_decision':'not_verified'}
    result=evaluate_release(fd_lab,ref,[record,late],end)
    assert result['status']=='not_verified' and not any(r['status']=='approved' for r in result['requirements'][:2])
    future={**record,'evaluation_at':'2026-12-12T13:01:00+00:00'}
    assert all(r['status']=='not_verified' for r in evaluate_release(fd_lab,ref,[future],end)['requirements'][:2])
    fixture={**record,'environment':'isolated_fixture'};contract['requirements'][0]['selector']['environment']='isolated_fixture';write(ref,contract)
    assert evaluate_release(fd_lab,ref,[fixture],end)['status']=='not_verified'


def test_m8_semantic_review_needs_real_separate_bound_original(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import semantic_review
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    from mcp_server.diagnostics.uve_triage_store import sha256
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    write('review/authorization.json',{'source':'explicit user review request'})
    write('review/assignment.json',{'reviewer_task':'independent-review-task','implementer_task':'implementing-task',
        'authorization_ref':'review/authorization.json','assigned_at':'2026-12-12T12:00:00Z'})
    write('review/plan.json',{'question':'actual scope'})
    policy={'assignment_ref':'review/assignment.json','receipt_ref':'review/receipt.json','required_criteria':['intent','authority'],'input_refs':['review/plan.json']}
    write(contract['semantic_review_policy_ref'],policy)
    raw={'schema_version':'lab_semantic_review.v1','reviewer_task':'independent-review-task','implementer_task':'implementing-task','authorization_ref':'review/authorization.json','heuristic_only':False,'completed_at':'2026-12-12T12:05:00Z','verdict':'approved','criteria':{'intent':'approved','authority':'approved'},
         'input_hashes':{'review/plan.json':sha256(fd_lab.path('review/plan.json').read_bytes())},'unresolved_blocking_findings':[]}
    write('review/original.json',raw)
    receipt={**raw,'schema_version':'lab_semantic_review.v1','authorization_ref':'review/authorization.json','heuristic_only':False,
        'raw_review_ref':'review/original.json','raw_review_sha256':sha256(fd_lab.path('review/original.json').read_bytes()),'completed_at':'2026-12-12T12:05:00Z'}
    write(policy['receipt_ref'],receipt)
    assert semantic_review(fd_lab,contract,cutoff='2026-12-12T12:06:00Z')['decision']=='approved'
    receipt['completed_at']='2026-12-12T12:05:30Z';write(policy['receipt_ref'],receipt)
    with pytest.raises(ContractError,match='differs_from_original'):semantic_review(fd_lab,contract)
    receipt['completed_at']=raw['completed_at'];write(policy['receipt_ref'],receipt)
    with pytest.raises(ContractError,match='time_outside_capture'):semantic_review(fd_lab,contract,cutoff='2026-12-12T12:04:00Z')
    fd_lab.path('review/plan.json').write_text('{}')
    with pytest.raises(ContractError,match='input_changed'):semantic_review(fd_lab,contract)
    receipt['reviewer_task']='implementing-task';write(policy['receipt_ref'],receipt)
    with pytest.raises(ContractError,match='independently_assigned'):semantic_review(fd_lab,contract)


def test_m8_other_approved_gate_is_not_engine_witness(fd_lab,monkeypatch):
    from mcp_server.diagnostics.uve_fractal_release import evaluate_release
    import mcp_server.diagnostics.uve_fractal_summary as summary
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    write(contract['candidate_ref'],candidate)
    write('config/witness-spec.json',{'golden_gate_id':'actual-witness-gate','golden_probe_ids':['dry_echo','engine_self_check'],'witness_evaluator_ref':'actual-witness-evaluator'})
    write('evidence/other-approved-gate.json',{'gate_id':'other-gate','decision':'approved','gate_evaluator_ref':'actual-witness-evaluator'})
    contract['requirements'].append({'requirement_id':'witness','owner_project_id':record['project_id'],'role':'engine_witness','kind':'engine_witness','source_ref':'config/witness-spec.json','original_gate_ref':'evidence/other-approved-gate.json','original_execution_ref':'evidence/not-a-witness.json'})
    write(ref,contract);monkeypatch.setattr(summary,'_engine_validate',lambda config,gate:True)
    result=evaluate_release(fd_lab,ref,[record],'2026-12-12T13:00:00Z')
    assert result['status']=='not_verified'
    assert result['requirements'][-1]['reason_refs']==['engine_witness_manifest_binding_mismatch']


def test_m8_mandatory_semantic_and_runtime_kind_cannot_be_removed(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import load_release_contract
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    contract['requirements']=[r for r in contract['requirements'] if r['kind']!='semantic_review'];write(ref,contract)
    with pytest.raises(ContractError,match='mandatory_independent'):load_release_contract(fd_lab,ref)
    contract['requirements'].append({'requirement_id':'semantic','owner_project_id':record['project_id'],'role':'semantic_review','kind':'semantic_review'})
    contract['requirements'][1]['kind']='semantic_review';write(ref,contract)
    with pytest.raises(ContractError,match='runtime_role_requires'):load_release_contract(fd_lab,ref)

def test_m8_delivery_hash_without_original_artifact_mapping_is_insufficient(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import evaluate_release
    write,ref,contract,record,candidate=_m8_release_case(fd_lab);write(contract['candidate_ref'],candidate)
    record.pop('runtime_artifacts')
    result=evaluate_release(fd_lab,ref,[record],'2026-12-12T13:00:00Z')
    assert result['status']=='not_verified'
    assert result['requirements'][1]['reason_refs']==['original_runtime_artifact_mapping_missing_or_mismatched']


def test_m8_release_cli_timeout_is_structured_not_verified(monkeypatch,capsys):
    import subprocess
    import scripts.uve.verify_lab_release as cli
    def unavailable(*args,**kwargs):raise subprocess.TimeoutExpired('required gate evaluator',1)
    monkeypatch.setattr(cli,'verification_summary',unavailable)
    assert cli.main([])==2
    report=json.loads(capsys.readouterr().out)
    assert report['uve_status']=='not_verified' and report['coverage_gaps'][0]['error_class']=='TimeoutExpired'


def test_m8_native_original_relative_profile_matches_same_absolute_binding(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import evaluate_release
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    contract['requirements'][0]['selector']['profile_ref']=str(fd_lab.pipeline/record['profile_ref'])
    write(ref,contract);write(contract['candidate_ref'],candidate)
    assert evaluate_release(fd_lab,ref,[record],'2026-12-12T13:00:00Z')['status']=='approved'


def test_m8_component_ownership_source_hash_cannot_drift(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import load_release_contract
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    from mcp_server.diagnostics.uve_triage_store import sha256
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    source='config/component-owner.json'
    write(source,{'component':'source-declared-component','owner':record['project_id']})
    contract['indexed_project_dispositions'].append({'project_id':'source-declared-component',
        'disposition':'included','owner_project_id':record['project_id'],'source_ref':source,
        'source_sha256':sha256(fd_lab.path(source).read_bytes())})
    write(ref,contract)
    assert load_release_contract(fd_lab,ref)['indexed_project_dispositions'][-1]['owner_project_id']==record['project_id']
    write(source,{'component':'different-component','owner':'different-owner'})
    with pytest.raises(ContractError,match='ownership_source_changed'):load_release_contract(fd_lab,ref)


@pytest.mark.parametrize('verdict',['failed','not_verified','passed'])
def test_m8_later_original_required_probe_without_gate_blocks_approval(fd_lab_summary,monkeypatch,verdict):
    from mcp_server.diagnostics.uve_triage_store import open_store,transaction,stable_id,sha256
    import mcp_server.diagnostics.uve_fractal_summary as summary
    config=fd_lab_summary;case=EventCase(config)
    profile=config.root/'scope-profile.json';profile.write_text('{}',encoding='utf-8')
    log=json.loads((config.pipeline/'config/uve/uve_log_root.json').read_text(encoding='utf-8'))['log_dir']
    subject={'project_id':case.project,'environment':'fixture','identity_sha256':'original-candidate'}
    old={'probe_run_id':'old','probe':{'probe_id':'command_check'},'subject_identity':subject,
         'profile_ref':str(profile),'completed_at':'2026-12-12T12:00:00Z','verdict':'passed','toctou':{}}
    newer={**old,'probe_run_id':'newer','completed_at':'2026-12-12T12:02:00Z','verdict':verdict}
    gate={'trust_chain_ref':'real-original-id','gate_id':'command_check','decision':'approved',
          'evaluated_at':'2026-12-12T12:01:00Z','gate_evaluator_ref':'independent-contract',
          'subject_identity_sha256':subject['identity_sha256'],'probe_receipt_refs':[{'probe_run_id':'old'}]}
    def evidence(db,key,relative,document):
        path=config.pipeline/relative;path.parent.mkdir(parents=True,exist_ok=True)
        raw=json.dumps(document).encode();path.write_bytes(raw)
        db.execute('INSERT INTO evidence_refs VALUES(?,?,?,?,?,?,?,?)',(key,'pipeline',relative,sha256(raw),'authoritative','fixture',len(raw),'application/json'))
    with open_store(config) as db,transaction(db):
        case.context(db);evidence(db,'gate',log+'/gates/real-original-id.json',gate)
        evidence(db,'old-receipt',log+'/probes/old.json',old)
        db.execute("INSERT INTO probes VALUES('command_check',NULL,NULL)")
        db.execute('INSERT INTO probe_results VALUES(?,?,?,?,?,?,?,?,?,?)',('old',case.run,'command_check','pass',None,'gate','old-receipt',subject['identity_sha256'],None,'passed'))
        db.execute('INSERT INTO gate_links VALUES(?,?,?,?,?,?)',('old','gate','command_check','approved',1,case.at))
    monkeypatch.setattr(summary,'_engine_validate',lambda config,gate:True)
    before=summary.verification_summary(config,project=case.project)
    assert before['scoped_uve_approvals']==1
    # Deliberately not indexed: registered original-store coverage must find it.
    path=config.pipeline/log/'probes/newer.json';path.write_text(json.dumps(newer),encoding='utf-8')
    after=summary.verification_summary(config,project=case.project)
    assert after['scoped_uve_approvals']==0 and after['unique_gate_receipts']==1
    history=after['original_gate_history'][0]
    assert history['recorded_decision']=='approved'
    assert history['ungated_required_attempts'][0]['probe_run_id']=='newer'
    assert history['ungated_required_attempts'][0]['reported_verdict']==verdict
    # A probe after the requested capture, or an older original, cannot block it.
    assert summary.verification_summary(config,project=case.project,cutoff='2026-12-12T12:01:30Z')['scoped_uve_approvals']==1
    newer['completed_at']='2026-12-12T11:59:00Z';path.write_text(json.dumps(newer),encoding='utf-8')
    assert summary.verification_summary(config,project=case.project)['scoped_uve_approvals']==1
    # Preserve the index/native identity check: its label cannot name another gate.
    with open_store(config) as db,transaction(db):
        db.execute("UPDATE gate_links SET gate_id='other-gate'")
    mismatch=summary.verification_summary(config,project=case.project)
    assert mismatch['scoped_uve_approvals']==0
    assert 'indexed_native_gate_id_mismatch' in mismatch['original_gate_history'][0]['reason_refs']


def test_m8_required_attempt_scope_and_compatible_gate_coverage(fd_lab_summary):
    from copy import deepcopy
    from mcp_server.diagnostics.uve_fractal_summary import _attempt_coverage
    config=fd_lab_summary
    record={'project_id':'target-project','environment':'development','profile_ref':'original-profile',
            'subject_identity_hash':'candidate','gate_id':'command_check','target_delivery_binding':'delivery',
            'attempt_at':'2026-12-12T12:00:00+00:00','evaluation_at':'2026-12-12T12:01:00+00:00',
            'freshness':'current','reason_refs':[],'original_probe_ids':['old']}
    probe={'probe_run_id':'new','probe':{'probe_id':'command_check'},'profile_ref':'original-profile',
           'subject_identity':{'project_id':'target-project','environment':'development','identity_sha256':'candidate'},
           'toctou':{'runtime_delivery_binding_sha256':'delivery'},'completed_at':'2026-12-12T12:02:00Z','verdict':'failed'}
    end='2026-12-12T13:00:00+00:00'
    def check(value,others=()):
        rows=[deepcopy(record),*deepcopy(others)]
        _attempt_coverage(config,rows,[{'document':value,'source_refs':['original']}],end,set())
        return rows[0]['ungated_required_attempts']
    assert check(probe)
    for key,value in (('profile_ref','unrelated-profile'),):
        assert not check({**probe,key:value})
    assert not check({**probe,'subject_identity':{**probe['subject_identity'],'environment':'other-environment'}})
    assert not check({**probe,'subject_identity':{**probe['subject_identity'],'project_id':'other-project'}})
    assert not check({**probe,'probe':{'probe_id':'unrequired-probe'}})
    assert not check({**probe,'toctou':{'runtime_delivery_binding_sha256':'other-delivery'}})
    assert check({**probe,'toctou':{}})
    assert check({**probe,'subject_identity':{**probe['subject_identity'],'identity_sha256':None}})
    assert check({**probe,'subject_identity':{**probe['subject_identity'],'environment':None}})
    assert check({**probe,'probe':{'probe_id':None}})
    assert check({**probe,'subject_identity':{**probe['subject_identity'],'environment':''}})
    assert check({**probe,'probe':{'probe_id':''}})
    assert check({**probe,'toctou':{'runtime_delivery_binding_sha256':''}})
    covered={**record,'original_probe_ids':['new'],'attempt_at':'2026-12-12T12:02:00+00:00','evaluation_at':'2026-12-12T12:03:00+00:00'}
    assert not check(probe,[covered])
    assert check(probe,[{**covered,'gate_id':'other-gate'}])
    assert check(probe,[{**covered,'evaluation_at':'2026-12-12T13:01:00+00:00'}])
    untimed={key:value for key,value in probe.items() if key!='completed_at'}
    assert check(untimed)[0]['attempt_at'] is None


def test_m8_explicit_source_candidate_does_not_inherit_other_candidates(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import evaluate_release
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    contract['requirements'][0]['candidate_subject_required']=True
    write(ref,contract);write(contract['candidate_ref'],candidate)
    old={**record,'subject_identity_hash':'other-candidate','attempt_at':None,'evaluation_at':None}
    end='2026-12-12T13:00:00Z'
    assert evaluate_release(fd_lab,ref,[record,old],end)['requirements'][0]['status']=='approved'
    unknown={**old,'subject_identity_hash':None}
    assert evaluate_release(fd_lab,ref,[record,unknown],end)['requirements'][0]['status']=='not_verified'
    assert evaluate_release(fd_lab,ref,[record,{**old,'subject_identity_hash':record['subject_identity_hash']}],end)['requirements'][0]['status']=='not_verified'
    blocked={**record,'ungated_required_attempts':[{'probe_run_id':'newer','subject_identity_hash':record['subject_identity_hash']}]}
    assert evaluate_release(fd_lab,ref,[blocked],end)['requirements'][0]['status']=='not_verified'
    unknown_blocker={**record,'ungated_required_attempts':[{'probe_run_id':'unknown-subject','subject_identity_hash':None}]}
    assert evaluate_release(fd_lab,ref,[unknown_blocker],end)['requirements'][0]['status']=='not_verified'
    timed_unknown={**record,'subject_identity_hash':None}
    assert evaluate_release(fd_lab,ref,[record,timed_unknown],end)['requirements'][0]['status']=='not_verified'


def test_m8_authority_contract_drift_invalidates_release_and_semantic_review(fd_lab):
    from mcp_server.diagnostics.uve_fractal_release import load_release_contract,semantic_review
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    from mcp_server.diagnostics.uve_triage_store import sha256
    write,ref,contract,record,candidate=_m8_release_case(fd_lab)
    authority=write('config/domain-contract.json',{'required':'original acceptance'})
    contract['authority_input_hashes']={authority:sha256(fd_lab.path(authority).read_bytes())};write(ref,contract)
    assert load_release_contract(fd_lab,ref)==contract
    assert semantic_review(fd_lab,contract)['decision']=='approved'
    write(authority,{'required':'changed after review'})
    with pytest.raises(ContractError,match='release_authority_input_changed'):load_release_contract(fd_lab,ref)
    with pytest.raises(ContractError,match='release_authority_input_changed'):semantic_review(fd_lab,contract)


def test_m8_unknown_original_scope_cannot_disappear_in_filtered_collection(fd_lab_summary):
    from mcp_server.diagnostics.uve_triage_store import open_store
    from mcp_server.diagnostics.uve_fractal_summary import _original_attempts
    config=fd_lab_summary
    log=json.loads((config.pipeline/'config/uve/uve_log_root.json').read_text(encoding='utf-8'))['log_dir']
    path=config.pipeline/log/'probes/uncertain.json'
    document={'probe_run_id':'uncertain','probe':{'probe_id':'command_check'},'profile_ref':'original-profile',
              'subject_identity':{'project_id':'target-project','environment':'development','identity_sha256':'candidate'},
              'completed_at':'2026-12-12T12:02:00Z','verdict':'not_verified','toctou':{}}
    with open_store(config):pass
    for field in ('project_id','environment','identity_sha256'):
        for missing in (None,''):
            value={**document,'subject_identity':{**document['subject_identity'],field:missing}}
            path.write_text(json.dumps(value),encoding='utf-8')
            with open_store(config,readonly=True) as db:
                originals,gaps,failed=_original_attempts(db,config,'target-project')
            assert originals==[] and gaps and None in failed
    # A known foreign project can be excluded; it is not an unknown identity.
    path.write_text(json.dumps({**document,'subject_identity':{**document['subject_identity'],'project_id':'known-foreign-project'}}),encoding='utf-8')
    with open_store(config,readonly=True) as db:
        originals,gaps,failed=_original_attempts(db,config,'target-project')
    assert originals==[] and gaps==[] and failed==set()


def _universal_adapter(config, producer_ref, **extra):
    binding = config.document('config/lab_uve_engine_binding.json')
    policy = config.document(config.policy('fractal_discovery_ref')['emit_policy_ref'])
    body = {
        'producer_ref': producer_ref,
        'source_system_id': producer_ref + '_source',
        'project_id': binding['project_id'],
        'event_types': list(policy['event_fields']),
        'capabilities': ['nodes', 'hypotheses', 'candidates', 'generative_recursion'],
        'supported_versions': ['1'],
        'diagnostic_environment': 'diagnostic_capture',
        'root_question': 'Which scoped observations require further investigation?',
        'root_discriminator_ref': 'inspect_original_scoped_observations',
        'finding_question_template': 'Does diagnostic {code} apply to the observed subject?',
        'hypothesis_template': 'Diagnostic {code} explains the scoped observation',
        'candidate_origin': 'diagnostic_observation',
        'candidate_origins': [
            'diagnostic_observation', 'architectural_hypothesis', 'module_dependency',
            'unregistered_observation', 'derived_lineage'],
        'taxonomy_binding_ref': 'uve_failure_classes',
        'evidence_source_refs': ['document_rag'],
        'identity_fields': ['code'],
    }
    body.update(extra)
    path = config.root / 'config' / 'uve_fractal_discovery_adapters' / (producer_ref + '.json')
    path.write_text(json.dumps(body), encoding='utf-8')
    return body


def test_u_unknown_producer_and_origin_are_rejected(fd_lab):
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError, contracts, producer_project
    with pytest.raises(ContractError, match='unknown_producer'):
        producer_project(fd_lab, contracts(fd_lab), 'missing-producer', 'ailab_engine')
    case = EventCase(fd_lab)
    payload = {**case.generation('known-origin')['payload'], 'candidate_origin': 'not-a-declared-origin', 'attempt_id': 'bad-origin'}
    with pytest.raises(ContractError, match='unknown_candidate_origin'):
        case.event('candidate_generated', payload)


def test_u_structural_recursion_uses_the_adapter_child_field(fd_lab):
    from mcp_server.diagnostics.uve_fractal_producers import enrich_triage_report
    _universal_adapter(fd_lab, 'fixture_structural', capabilities=['nodes', 'hypotheses'], children_field='nested')
    report = {'generated_at': '2026-12-14T22:00:00+00:00', 'run_id': 'structural', 'findings': [{
        'code': 'parent-code', 'nested': [{'code': 'child-code'}],
    }]}
    enrich_triage_report(fd_lab.root, 'fixture_structural', report, records=report['findings'])
    nodes = [row['payload'] for row in report['discovery_events'] if row['event_type'] == 'node_created']
    assert any(row['question'].endswith('child-code') or 'child-code' in row['question'] for row in nodes)
    assert not any(row['event_type'] == 'node_transition' and row['payload'].get('to_state') == 'answered'
                   for row in report['discovery_events'])
    assert 'discovery_termination' not in report


def test_u_generative_recursion_without_children_field(fd_lab):
    from mcp_server.diagnostics.uve_fractal_contracts import contracts
    from mcp_server.diagnostics.uve_fractal_producers import enrich_triage_report
    from mcp_server.diagnostics.uve_fractal_universal import discover
    from mcp_server.diagnostics.uve_triage_store import discovery_session_id, json_text, sha256
    _universal_adapter(fd_lab, 'fixture_generative')
    report = {'run_id': 'generative'}
    evidence = ['evidence-a']
    records = [{'code': 'not-in-the-failure-catalog', 'evidence_refs': evidence, 'contradicting_refs': ['counter-a']}]
    events, gaps, termination = discover(
        fd_lab, 'fixture_generative', report, records,
        occurred_at='2026-12-14T22:00:00+00:00', project_id=EventCase(fd_lab).project)
    assert not gaps
    sessions = {row['session_id'] for row in events}
    assert sessions == {discovery_session_id('fixture_generative', report['run_id'], sha256(json_text(report).encode()))}
    policy = contracts(fd_lab)['generator_policy']
    gap_nodes = [row for row in events if row['event_type'] == 'node_created'
                 and row['payload'].get('discriminator_ref') == records[0]['code']
                 and row['payload'].get('question') == policy['question_templates']['unregistered_code_question'].replace('{code}', records[0]['code'])]
    assert gap_nodes
    assert all(row['payload']['supporting_refs'] == evidence and row['payload']['contradicting_refs'] == ['counter-a'] for row in gap_nodes)
    assert any(row['event_type'] == 'hypothesis_created' for row in events)
    assert any(row['event_type'] == 'candidate_generated' and row['payload']['candidate_kind'] == 'unregistered_observation'
               for row in events)
    assert termination['converged'] is False
    assert termination['verification_receipts']['approves_gate'] is False
    assert termination['security_audit']['status'] != 'approved'
    enriched = {
        'generated_at': '2026-12-14T22:00:00+00:00',
        'run_id': 'generative-enrich',
        'findings': records,
    }
    enrich_triage_report(fd_lab.root, 'fixture_generative', enriched, records=records)
    enriched_sessions = {row['session_id'] for row in enriched['discovery_events']}
    assert len(enriched_sessions) == 1
    opened = [row for row in enriched['discovery_events'] if row['event_type'] == 'session_opened']
    assert len(opened) == 1 and opened[0]['session_id'] == next(iter(enriched_sessions))
    assert all(row['session_id'] == opened[0]['session_id'] for row in enriched['discovery_events'])
    missing = policy['question_templates']['missing_dependency_question']
    blank = policy['question_templates']['dependency_question'].replace('{from_module}', '').replace('{to_module}', '')
    questions = [row['payload'].get('question') for row in enriched['discovery_events'] if row['event_type'] == 'node_created']
    assert missing in questions and blank not in questions
    enriched_gaps = [row for row in enriched['discovery_events'] if row['event_type'] == 'node_created'
                     and row['payload'].get('discriminator_ref') == records[0]['code']]
    assert enriched_gaps and all(row['payload'].get('supporting_refs') == evidence for row in enriched_gaps)


def test_u_registered_generator_emits_its_declared_question_type(fd_lab):
    from mcp_server.diagnostics.uve_fractal_universal import discover
    _universal_adapter(fd_lab, 'fixture_generator')
    events, gaps, termination = discover(
        fd_lab, 'fixture_generator', {'run_id': 'generator'}, [{
            'generator_id': 'registered_question_type', 'question': 'What boundary is missing?',
            'discriminator_ref': 'registered_generator_question', 'code': 'registered_generator_question',
        }], occurred_at='2026-12-14T22:00:00+00:00', project_id=EventCase(fd_lab).project)
    assert not gaps
    typed = [row for row in events if row['payload'].get('question_type') == 'registered_generator_question']
    assert typed and termination['converged'] is False


def test_u_dedupe_merges_evidence_and_reopen_keeps_it(fd_lab):
    from mcp_server.diagnostics.uve_fractal_contracts import contracts
    from mcp_server.diagnostics.uve_fractal_universal import dedupe_observations
    policy = contracts(fd_lab)['deduplication_policy']
    shared = {'rule_id': 'same-rule', 'failure_scope': 'same-scope', 'normalized_subject_ref': 'same-subject', 'audit_finding_ref': 'same-finding'}
    merged = dedupe_observations(policy, [
        {**shared, 'supporting_refs': ['left'], 'contradicting_refs': []},
        {**shared, 'supporting_refs': ['right'], 'contradicting_refs': ['counter']},
    ])
    assert len(merged) == 1
    assert merged[0]['supporting_refs'] == ['left', 'right']
    assert merged[0]['contradicting_refs'] == ['counter']
    reopened = dedupe_observations(policy, [
        {**shared, 'supporting_refs': ['left']},
        {**shared, 'supporting_refs': ['right'], 'reopen_trigger': 'contradicting_evidence'},
    ])
    assert len(reopened) == 2
    assert 'left' in reopened[0]['supporting_refs'] and 'right' in reopened[0]['supporting_refs']


def test_u_dependency_edge_or_blocked_without_source(fd_lab):
    from mcp_server.diagnostics.uve_fractal_contracts import contracts
    from mcp_server.diagnostics.uve_fractal_universal import discover
    project = EventCase(fd_lab).project
    _universal_adapter(fd_lab, 'fixture_blocked')
    blocked, _, _ = discover(fd_lab, 'fixture_blocked', {'run_id': 'blocked'}, [],
        occurred_at='2026-12-14T22:00:00+00:00', project_id=project)
    assert any(row['event_type'] == 'node_transition' and row['payload']['to_state'] == 'blocked' for row in blocked)
    policy = contracts(fd_lab)['generator_policy']
    missing = policy['question_templates']['missing_dependency_question']
    blank = policy['question_templates']['dependency_question'].replace('{from_module}', '').replace('{to_module}', '')
    assert {row['session_id'] for row in blocked} and len({row['session_id'] for row in blocked}) == 1
    assert any(row['payload'].get('question') == missing for row in blocked)
    assert all(row['payload'].get('question') != blank for row in blocked)
    source = fd_lab.root / 'config' / 'fixture_dependencies.json'
    source.write_text(json.dumps({'pairs_field': 'edges', 'edges': [
        {'from': 'module-a', 'to': 'module-b'}, {'from': 'module-b', 'to': 'module-c'}]}), encoding='utf-8')
    _universal_adapter(fd_lab, 'fixture_dependencies', dependency_source_ref='config/fixture_dependencies.json')
    linked, _, _ = discover(fd_lab, 'fixture_dependencies', {'run_id': 'deps'}, [],
        occurred_at='2026-12-14T22:00:00+00:00', project_id=project)
    assert any(row['event_type'] == 'edge_created' and row['payload']['edge_kind'] == 'depends_on' for row in linked)
    document = json.loads(source.read_text(encoding='utf-8'))
    questions = [row['payload'].get('question') for row in linked if row['event_type'] == 'node_created']
    for pair in document[document['pairs_field']]:
        assert any(pair['from'] in question and pair['to'] in question for question in questions)


def test_u_unopened_session_is_pending_and_shared_session_ingests(fd_lab):
    import os
    from mcp_server.diagnostics.uve_fractal_producers import enrich_triage_report
    from mcp_server.diagnostics.uve_triage_store import json_text, open_store, sha256, stable_id, transaction
    case = EventCase(fd_lab)
    with open_store(fd_lab) as db, transaction(db):
        case.context(db)
        pending = case.ingest(db, [case.node('unopened')])
    assert pending['pending'] == 1 and pending['accepted'] == 0
    assert pending['reasons'][0]['reason'] == 'pending_session_dependency'
    _universal_adapter(fd_lab, 'fixture_ingest')
    evidence = ['triage-artifact']
    records = [{'code': 'not-in-the-failure-catalog', 'certainty': 'hypothesis',
        'statement': 'The code is outside the catalog', 'evidence_refs': evidence, 'contradicting_refs': []}]
    report = {'generated_at': '2026-12-14T22:00:00+00:00', 'run_id': 'ingest-replay', 'findings': records}
    enrich_triage_report(fd_lab.root, 'fixture_ingest', report, records=records)
    sessions = {row['session_id'] for row in report['discovery_events']}
    assert len(sessions) == 1
    assert any(row['event_type'] == 'session_opened' and row['session_id'] in sessions for row in report['discovery_events'])
    with open_store(fd_lab) as db, transaction(db):
        case.context(db)
        accepted = case.ingest(db, report['discovery_events'])
    assert accepted['rejected'] == 0 and accepted['pending'] == 0
    assert accepted['accepted'] == len(report['discovery_events'])
    root = os.environ.get('UVE_NOTEPAD_MD_ROOT')
    if not root:
        return
    historical = os.path.join(root, 'logs', 'triage', 'notepad-resource-discovery.json')
    if not os.path.isfile(historical):
        return
    body = json.loads(open(historical, encoding='utf-8').read())
    opened = {row['session_id'] for row in body['discovery_events'] if row['event_type'] == 'session_opened'}
    orphans = [row for row in body['discovery_events'] if row['session_id'] not in opened]
    assert orphans
    project = orphans[0]['project_id']
    run = stable_id('historical-orphan', project)
    evidence_id = stable_id('historical-orphan', 'evidence')
    with open_store(fd_lab) as db, transaction(db):
        db.execute('INSERT OR IGNORE INTO projects(project_id) VALUES(?)', (project,))
        db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?,?,?,NULL)', (run, project, 'triage_session', case.at, case.at, 'observed', '{}'))
        db.execute('INSERT OR IGNORE INTO evidence_refs VALUES(?,?,?,?,?,?,?,?)',
            (evidence_id, 'lab', 'historical.json', sha256(b'{}'), 'derived', 'fixture', 2, 'application/json'))
        from mcp_server.diagnostics.uve_fractal_events import ingest_events
        orphan_result = ingest_events(db, fd_lab, orphans, run, evidence_id, native_project=project)
    assert orphan_result['pending'] == len(orphans)
    assert all(row['reason'] == 'pending_session_dependency' for row in orphan_result['reasons'])
    replay = {'generated_at': body['generated_at'], 'run_id': body['run_id'], 'notepad_observations': body['notepad_observations']}
    enrich_triage_report(fd_lab.root, 'notepad_md', replay, records=body['notepad_observations'])
    replay_sessions = {row['session_id'] for row in replay['discovery_events']}
    assert len(replay_sessions) == 1
    assert any(row['event_type'] == 'session_opened' for row in replay['discovery_events'])
    observed = body['notepad_observations'][0]['evidence_refs']
    carried = [row for row in replay['discovery_events'] if row['event_type'] == 'node_created'
               and row['payload'].get('discriminator_ref') == body['notepad_observations'][0]['code']]
    assert carried and all(row['payload'].get('supporting_refs') == observed for row in carried)
    assert replay['discovery_termination']['verification_receipts']['approves_gate'] is False
    replay_run = stable_id('historical-replay', project)
    replay_evidence = stable_id('historical-replay', 'evidence')
    with open_store(fd_lab) as db, transaction(db):
        db.execute('INSERT OR IGNORE INTO projects(project_id) VALUES(?)', (project,))
        db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?,?,?,NULL)', (replay_run, project, 'triage_session', case.at, case.at, 'observed', '{}'))
        db.execute('INSERT OR IGNORE INTO evidence_refs VALUES(?,?,?,?,?,?,?,?)',
            (replay_evidence, 'lab', 'replay.json', sha256(json_text(replay).encode()), 'derived', 'fixture', 2, 'application/json'))
        from mcp_server.diagnostics.uve_fractal_events import ingest_events
        replay_result = ingest_events(db, fd_lab, replay['discovery_events'], replay_run, replay_evidence, native_project=project)
    assert replay_result['rejected'] == 0 and replay_result['pending'] == 0
    assert replay_result['accepted'] == len(replay['discovery_events'])


def test_u_identical_statement_cannot_reuse_another_candidate_proof(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store, transaction
    case = EventCase(fd_lab)
    statement = 'The same words describe two candidates'
    policy_path = fd_lab.path(fd_lab.policy('fractal_discovery_ref')['summary_policy_ref'])
    policy = json.loads(policy_path.read_text(encoding='utf-8'))
    policy['claim_contracts']['hypothesis_confirmation'] = {
        'hypothesis_statement': statement, 'criterion_ref': 'hypothesis_confirmation'}
    policy_path.write_text(json.dumps(policy), encoding='utf-8')
    opened = case.opened()
    proof = {'contract_ref': 'hypothesis_confirmation', 'candidate_id': 'candidate-a', 'candidate_hash': opened['payload']['subject_hash']}
    hypothesis = case.event('hypothesis_created', {
        'hypothesis_id': 'same-words', 'node_id': 'root', 'statement': statement, 'criterion_ref': 'hypothesis_confirmation'})
    confirmation = case.event('hypothesis_transition', {
        'hypothesis_id': 'same-words', 'from_state': 'proposed', 'to_state': 'confirmed', 'reason_ref': 'other-candidate',
        'candidate_id': 'candidate-b', 'proof': proof})
    with open_store(fd_lab) as db, transaction(db):
        case.context(db)
        assert case.ingest(db, [opened, case.node('root'), hypothesis])['accepted'] == 3
        result = case.ingest(db, [confirmation])
    assert result['rejected'] == 1
    assert 'claim_candidate_or_assertion_mismatch' in result['reasons'][0]['reason']


def test_u_budget_exhaustion_is_not_convergence_and_audit_stays_separate(fd_lab):
    from mcp_server.diagnostics.uve_fractal_universal import discover
    ingest_path = fd_lab.path(fd_lab.policy('fractal_discovery_ref')['ingest_ref'])
    ingest = json.loads(ingest_path.read_text(encoding='utf-8'))
    ingest['max_records_per_source'] = 1
    ingest_path.write_text(json.dumps(ingest), encoding='utf-8')
    _universal_adapter(fd_lab, 'fixture_budget')
    events, gaps, termination = discover(
        fd_lab, 'fixture_budget', {'run_id': 'budget'}, [
            {'code': 'unknown-one', 'supporting_refs': ['e1']},
            {'code': 'unknown-two', 'supporting_refs': ['e2']},
        ], occurred_at='2026-12-14T22:00:00+00:00', project_id=EventCase(fd_lab).project)
    assert 'policy_budget' in gaps
    assert termination['converged'] is False
    assert termination['termination_reason'] == 'policy_budget'
    assert termination['security_audit']['status'] == 'not_assessed'
    assert 'probe_run_id' not in termination['security_audit']
    assert events


def test_u_answered_requires_evidence_and_catalog_stays_closed(fd_lab):
    from mcp_server.diagnostics.uve_triage_store import open_store, transaction, sha256
    from mcp_server.diagnostics.uve_fractal_universal import discover
    case = EventCase(fd_lab)
    opened = case.opened()
    unanswered = case.event('node_transition', {
        'node_id': 'root', 'from_state': 'queued', 'to_state': 'answered', 'reason_ref': 'missing-evidence'})
    with open_store(fd_lab) as db, transaction(db):
        case.context(db)
        assert case.ingest(db, [opened, case.node('root')])['accepted'] == 2
        result = case.ingest(db, [unanswered])
    assert result['rejected'] == 1 and 'answered_evidence_required' in result['reasons'][0]['reason']
    bindings = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['taxonomy_bindings_ref'])['bindings']
    catalog = fd_lab.path(next(iter(bindings.values()))['document_ref'])
    before = sha256(catalog.read_bytes())
    _universal_adapter(fd_lab, 'fixture_catalog')
    events, _, termination = discover(
        fd_lab, 'fixture_catalog', {'run_id': 'catalog'}, [{'code': 'not-in-the-failure-catalog'}],
        occurred_at='2026-12-14T22:00:00+00:00', project_id=case.project)
    assert sha256(catalog.read_bytes()) == before
    assert any(row['event_type'] == 'candidate_generated' for row in events)
    assert not any(row['event_type'] == 'hypothesis_transition' and row['payload'].get('to_state') == 'confirmed' for row in events)
    assert termination['converged'] is False


def test_u_unknown_generator_and_other_adapter_keep_separate_candidates(fd_lab):
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    from mcp_server.diagnostics.uve_fractal_universal import discover
    project = EventCase(fd_lab).project
    _universal_adapter(fd_lab, 'fixture_left')
    with pytest.raises(ContractError, match='unknown_generator_id'):
        discover(fd_lab, 'fixture_left', {'run_id': 'unknown-generator'}, [{
            'generator_id': 'not-registered', 'question': 'What is missing?', 'discriminator_ref': 'registered_generator_question',
        }], occurred_at='2026-12-14T22:00:00+00:00', project_id=project)
    shared = {
        'code': 'not-in-the-failure-catalog', 'rule_id': 'same-rule', 'failure_scope': 'same-scope',
        'normalized_subject_ref': 'same-subject', 'audit_finding_ref': 'same-finding',
        'supporting_refs': ['shared-evidence'],
    }
    _universal_adapter(fd_lab, 'fixture_right')
    left, _, _ = discover(fd_lab, 'fixture_left', {'run_id': 'left'}, [shared],
        occurred_at='2026-12-14T22:00:00+00:00', project_id=project)
    right, _, _ = discover(fd_lab, 'fixture_right', {'run_id': 'right'}, [shared],
        occurred_at='2026-12-14T22:00:00+00:00', project_id=project)
    left_ids = {row['payload']['candidate_id'] for row in left if row['event_type'] == 'candidate_generated'}
    right_ids = {row['payload']['candidate_id'] for row in right if row['event_type'] == 'candidate_generated'}
    assert left_ids and right_ids and left_ids.isdisjoint(right_ids)


def test_u_excluded_ingest_projects_are_not_a_discovery_filter(fd_lab):
    from mcp_server.diagnostics.uve_fractal_universal import discover
    excluded = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['ingest_ref'])['excluded_project_ids']
    assert excluded
    _universal_adapter(fd_lab, 'fixture_unfiltered')
    events, _, termination = discover(
        fd_lab, 'fixture_unfiltered', {'run_id': 'unfiltered'}, [{'code': 'not-in-the-failure-catalog'}],
        occurred_at='2026-12-14T22:00:00+00:00', project_id=excluded[0])
    assert events and termination is not None


def _loop_subject(config, name, text):
    from mcp_server.diagnostics.uve_triage_store import sha256
    relative = 'config/uve_fractal_discovery_adapters/' + name
    path = config.path(relative)
    path.write_text(text, encoding='utf-8')
    return relative, sha256(path.read_bytes())


def _arm_loop_verifier(config, decision):
    proof = config.document(config.policy('fractal_discovery_ref')['proof_ref'])
    verification = config.document(config.policy('fractal_discovery_ref')['verification_ref'])
    evaluator = next(item for item in proof['allowed_evaluator_refs'] if item != verification['actor_ref'])
    script = config.root / 'scripts' / 'stub_loop_verify.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        'import json\nfrom pathlib import Path\n'
        'log = Path("config/loop_verify_calls.json")\n'
        'calls = json.loads(log.read_text(encoding="utf-8")) if log.exists() else []\n'
        'sequence = Path("config/loop_receipt_sequence.json")\n'
        'if sequence.exists():\n'
        '    rows = json.loads(sequence.read_text(encoding="utf-8"))\n'
        '    decision = rows[min(len(calls), len(rows) - 1)]\n'
        'else:\n'
        '    decision = json.loads(Path("config/loop_receipt_decision.json").read_text(encoding="utf-8"))\n'
        'calls.append(decision["gate_decision"])\n'
        'log.write_text(json.dumps(calls), encoding="utf-8")\n'
        'print(json.dumps(decision))\n',
        encoding='utf-8')
    receipt = {
        'gate_decision': decision,
        'gate_evaluator_ref': evaluator,
        'gate': {'decision': decision, 'gate_evaluator_ref': evaluator},
    }
    config.path('config/loop_receipt_decision.json').write_text(json.dumps(receipt), encoding='utf-8')
    policy_path = config.path(config.policy('fractal_discovery_ref')['execution_loop_policy_ref'])
    policy = json.loads(policy_path.read_text(encoding='utf-8'))
    policy['verification_script_ref'] = 'scripts/stub_loop_verify.py'
    policy_path.write_text(json.dumps(policy), encoding='utf-8')
    return policy


def _loop_receipt(config, decision, *, independent):
    proof = config.document(config.policy('fractal_discovery_ref')['proof_ref'])
    verification = config.document(config.policy('fractal_discovery_ref')['verification_ref'])
    if independent:
        evaluator = next(item for item in proof['allowed_evaluator_refs'] if item != verification['actor_ref'])
    else:
        evaluator = verification['actor_ref']
    return {
        'gate_decision': decision,
        'gate_evaluator_ref': evaluator,
        'gate': {'decision': decision, 'gate_evaluator_ref': evaluator},
    }


def _loop_claim(config, name, before, after):
    relative, digest = _loop_subject(config, name, before)
    replacement = 'config/loop_replacement_' + name
    config.path(replacement).write_text(after, encoding='utf-8')
    return {'target_ref': relative, 'before_sha256': digest, 'replacement_ref': replacement}


def test_l_repairs_the_queue_until_idle_and_keeps_audit_separate(fd_lab):
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    from mcp_server.diagnostics.uve_triage_store import sha256
    _universal_adapter(fd_lab, 'fixture_loop', capabilities=['nodes'])
    _arm_loop_verifier(fd_lab, fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])['accepted_gate_decisions'][0])
    first = _loop_claim(fd_lab, 'loop_subject_a.txt', 'before-a', 'after-a')
    second = _loop_claim(fd_lab, 'loop_subject_b.txt', 'before-b', 'after-b')
    plan = run_execution_loop(
        fd_lab, 'fixture_loop', {'run_id': 'loop', 'records': []},
        [{'repair_claim': first}, {'repair_claim': second}],
        occurred_at='2026-12-14T23:20:00+00:00', project_id=EventCase(fd_lab).project)
    assert fd_lab.path(first['target_ref']).read_text(encoding='utf-8') == 'after-a'
    assert fd_lab.path(second['target_ref']).read_text(encoding='utf-8') == 'after-b'
    assert {row['candidate_id'] for row in plan['applied']} == {
        sha256(b'after-a'), sha256(b'after-b')}
    assert plan['termination_reason'] == 'repairs_verified'
    assert plan['converged'] is False
    assert plan['verification_receipts']['approves_gate'] is False
    assert plan['security_audit']['approves_gate'] is False
    assert plan['security_audit']['status'] != plan['verification_receipts']['post_accepted']
    calls = json.loads(fd_lab.path('config/loop_verify_calls.json').read_text(encoding='utf-8'))
    assert len(calls) >= 3
    assert all(row['repair_executed'] is False for row in plan['triage'])


def test_l_post_verification_rejection_restores_the_previous_bytes(fd_lab):
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    _universal_adapter(fd_lab, 'fixture_loop_rollback', capabilities=['nodes'])
    _arm_loop_verifier(fd_lab, 'not_verified')
    claim = _loop_claim(fd_lab, 'loop_subject_rollback.txt', 'keep-me', 'changed')
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_rollback', {'run_id': 'rollback'}, [{'repair_claim': claim}],
        occurred_at='2026-12-14T23:20:00+00:00', project_id=EventCase(fd_lab).project)
    assert fd_lab.path(claim['target_ref']).read_text(encoding='utf-8') == 'keep-me'
    assert plan['applied'] == []
    assert plan['termination_reason'] == 'verification_not_accepted'
    assert plan['verification_receipts']['approves_gate'] is False


def test_l_refuses_permission_expansion_and_forbidden_mutations(fd_lab):
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    from mcp_server.diagnostics.uve_triage_store import sha256
    _universal_adapter(fd_lab, 'fixture_loop_authority', capabilities=['nodes'])
    accepted = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])['accepted_gate_decisions'][0]
    _arm_loop_verifier(fd_lab, accepted)
    policy_ref = fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref']
    policy_path = fd_lab.path(policy_ref)
    before = policy_path.read_bytes()
    replacement = fd_lab.path('config/loop_authority_replacement.json')
    replacement.write_text(json.dumps({'verification_approves_gate': True}), encoding='utf-8')
    claim = {'target_ref': policy_ref, 'before_sha256': sha256(before), 'replacement_ref': 'config/loop_authority_replacement.json'}
    subject, digest = _loop_subject(fd_lab, 'loop_mutation_subject.txt', json.dumps({'ok': True}))
    mutated = fd_lab.path('config/loop_mutation_replacement.json')
    mutated.write_text(json.dumps({'verification_approves_gate': True}), encoding='utf-8')
    mutation = {'target_ref': subject, 'before_sha256': digest, 'replacement_ref': 'config/loop_mutation_replacement.json'}
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_authority', {'run_id': 'authority'},
        [{'repair_claim': claim}, {'repair_claim': mutation}],
        occurred_at='2026-12-14T23:20:00+00:00', project_id=EventCase(fd_lab).project)
    assert policy_path.read_bytes() == before
    assert json.loads(fd_lab.path(subject).read_text(encoding='utf-8')) == {'ok': True}
    assert plan['applied'] == []
    assert {row['reason'] for row in plan['refused']} >= {'authority_expansion_refused', 'forbidden_mutation'}
    assert plan['security_audit']['approves_gate'] is False


def test_l_triage_cannot_repair_and_budget_exhaustion_is_not_success(fd_lab):
    from mcp_server.diagnostics.uve_fractal_contracts import ContractError
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    _universal_adapter(fd_lab, 'fixture_loop_budget', capabilities=['nodes'])
    accepted = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])['accepted_gate_decisions'][0]
    _arm_loop_verifier(fd_lab, accepted)
    repair = fd_lab.path(fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])['repair_authorization_contract_ref'])
    blocked = json.loads(repair.read_text(encoding='utf-8'))
    blocked['triage_may_execute_repair'] = True
    repair.write_text(json.dumps(blocked), encoding='utf-8')
    with pytest.raises(ContractError, match='triage_cannot_execute_repair'):
        run_execution_loop(
            fd_lab, 'fixture_loop_budget', {'run_id': 'triage'}, [],
            occurred_at='2026-12-14T23:20:00+00:00', project_id=EventCase(fd_lab).project)
    blocked['triage_may_execute_repair'] = False
    repair.write_text(json.dumps(blocked), encoding='utf-8')
    budget_path = fd_lab.path(fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])['evidence_budget_ref'])
    budget = json.loads(budget_path.read_text(encoding='utf-8'))
    budget['max_evidence_refs'] = 1
    budget_path.write_text(json.dumps(budget), encoding='utf-8')
    first = _loop_claim(fd_lab, 'loop_budget_a.txt', 'budget-before', 'budget-after')
    second = _loop_claim(fd_lab, 'loop_budget_b.txt', 'stay', 'should-not-land')
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_budget', {'run_id': 'budget'},
        [{'repair_claim': first}, {'repair_claim': second}],
        occurred_at='2026-12-14T23:20:00+00:00', project_id=EventCase(fd_lab).project)
    assert fd_lab.path(first['target_ref']).read_text(encoding='utf-8') == 'budget-after'
    assert fd_lab.path(second['target_ref']).read_text(encoding='utf-8') == 'stay'
    assert plan['termination_reason'] == 'policy_budget'
    assert plan['converged'] is False


def test_l_unregistered_code_becomes_a_scenario_and_requeues(fd_lab):
    import subprocess
    import sys
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    _universal_adapter(fd_lab, 'fixture_loop_scenario', capabilities=['nodes'])
    accepted = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])['accepted_gate_decisions'][0]
    _arm_loop_verifier(fd_lab, accepted)
    code = 'not-in-the-failure-catalog'
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_scenario', {'run_id': 'scenario', 'historical_evidence_refs': ['historical-metrics']},
        [{'code': code}],
        occurred_at='2026-12-14T23:20:00+00:00', project_id=EventCase(fd_lab).project)
    assert plan['historical_observations'] == ['historical-metrics']
    assert plan['termination_reason'] == 'repairs_verified'
    assert len(plan['applied']) == 1
    generated = fd_lab.path(plan['applied'][0]['target_ref'])
    assert code in generated.read_text(encoding='utf-8')
    completed = subprocess.run(
        [sys.executable, '-B', '-m', 'pytest', '-q', '--tb=short', '-p', 'no:cacheprovider', str(generated)],
        cwd=fd_lab.root, capture_output=True, text=True, encoding='utf-8')
    assert completed.returncode == 0, completed.stdout


@pytest.mark.parametrize('decision_name,independent,kept', [
    ('accepted', True, True),
    ('accepted', False, False),
    ('unaccepted', True, False),
    ('unaccepted', False, False),
])
def test_l_rollback_unless_the_decision_is_accepted_and_the_evaluator_is_independent(fd_lab, decision_name, independent, kept):
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    policy = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])
    accepted = policy['accepted_gate_decisions'][0]
    decision = accepted if decision_name == 'accepted' else policy['unaccepted_gate_decision']
    assert decision not in policy['accepted_gate_decisions'] or decision_name == 'accepted'
    _universal_adapter(fd_lab, 'fixture_loop_matrix_' + decision_name + ('_independent' if independent else '_actor'), capabilities=['nodes'])
    _arm_loop_verifier(fd_lab, accepted)
    sequence = [
        _loop_receipt(fd_lab, accepted, independent=True),
        _loop_receipt(fd_lab, decision, independent=independent),
    ]
    fd_lab.path('config/loop_receipt_sequence.json').write_text(json.dumps(sequence), encoding='utf-8')
    claim = _loop_claim(fd_lab, 'loop_matrix.txt', 'matrix-before', 'matrix-after')
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_matrix_' + decision_name + ('_independent' if independent else '_actor'), {'run_id': 'matrix'},
        [{'repair_claim': claim}],
        occurred_at='2026-12-14T23:50:00+00:00', project_id=EventCase(fd_lab).project)
    observed = fd_lab.path(claim['target_ref']).read_text(encoding='utf-8')
    if kept:
        assert observed == 'matrix-after'
        assert plan['termination_reason'] == 'repairs_verified'
    else:
        assert observed == 'matrix-before'
        assert plan['applied'] == []
        assert plan['termination_reason'] == 'verification_not_accepted'
    assert plan['verification_receipts']['approves_gate'] is False


def test_l_created_changed_and_deleted_files_restore_together(fd_lab):
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    policy = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])
    accepted = policy['accepted_gate_decisions'][0]
    _universal_adapter(fd_lab, 'fixture_loop_restore', capabilities=['nodes'])
    _arm_loop_verifier(fd_lab, accepted)
    fd_lab.path('config/loop_receipt_sequence.json').write_text(json.dumps([
        _loop_receipt(fd_lab, accepted, independent=True),
        _loop_receipt(fd_lab, policy['unaccepted_gate_decision'], independent=True),
    ]), encoding='utf-8')
    removed_ref, removed_hash = _loop_subject(fd_lab, 'loop_removed.txt', 'restore-deleted')
    changed = _loop_claim(fd_lab, 'loop_changed.txt', 'restore-changed', 'restore-mutated')
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_restore', {'run_id': 'restore'}, [{
            'code': 'not-in-the-failure-catalog',
            'deletion_claim': {'target_ref': removed_ref, 'before_sha256': removed_hash},
            'repair_claim': changed,
        }],
        occurred_at='2026-12-14T23:50:00+00:00', project_id=EventCase(fd_lab).project)
    assert fd_lab.path(removed_ref).read_text(encoding='utf-8') == 'restore-deleted'
    assert fd_lab.path(changed['target_ref']).read_text(encoding='utf-8') == 'restore-changed'
    assert list(fd_lab.root.glob('tests/debug/generated/test_l_generated_*.py')) == []
    assert plan['applied'] == []
    assert plan['termination_reason'] == 'verification_not_accepted'


def test_l_new_strategy_is_isolated_before_it_can_repair(fd_lab):
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    policy = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])
    accepted = policy['accepted_gate_decisions'][0]
    _universal_adapter(fd_lab, 'fixture_loop_strategy', capabilities=['nodes'])
    _arm_loop_verifier(fd_lab, accepted)
    claim = _loop_claim(fd_lab, 'loop_strategy_subject.txt', 'strategy-before', 'strategy-after')
    proposal = {
        'schema_version': policy['strategy_schema_version'],
        'strategy_id': 'subject_replacement',
        'observation_selector': 'repair_claim_present',
        'operation_kind': 'evidence_bound_replacement',
        'required_claim_fields': ['target_ref', 'before_sha256', 'replacement_ref'],
        'claim_field': 'subject_claim',
        'suppress_record_field': 'repair_applied',
    }
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_strategy', {'run_id': 'strategy'},
        [{policy['strategy_proposal_field']: proposal, 'subject_claim': claim}],
        occurred_at='2026-12-14T23:50:00+00:00', project_id=EventCase(fd_lab).project)
    installed = fd_lab.path('config/uve_fractal_discovery_repair_strategies/subject_replacement.json')
    assert installed.is_file()
    assert json.loads(installed.read_text(encoding='utf-8'))['claim_field'] == 'subject_claim'
    assert fd_lab.path(claim['target_ref']).read_text(encoding='utf-8') == 'strategy-after'
    assert plan['termination_reason'] == 'repairs_verified'
    assert not fd_lab.path('logs/debug/incidents/' + policy['strategy_stage_name']).exists()
    refused_claim = _loop_claim(fd_lab, 'loop_strategy_refused.txt', 'stay-strategy', 'nope')
    refused = dict(proposal)
    refused['strategy_id'] = 'refused_replacement'
    refused['claim_field'] = 'other_claim'
    refused['verification_approves_gate'] = True
    refused_plan = run_execution_loop(
        fd_lab, 'fixture_loop_strategy', {'run_id': 'strategy-refused'},
        [{policy['strategy_proposal_field']: refused, 'other_claim': refused_claim}],
        occurred_at='2026-12-14T23:51:00+00:00', project_id=EventCase(fd_lab).project)
    assert not fd_lab.path('config/uve_fractal_discovery_repair_strategies/refused_replacement.json').exists()
    assert fd_lab.path(refused_claim['target_ref']).read_text(encoding='utf-8') == 'stay-strategy'
    assert any(row['reason'] == 'authority_expansion_refused' for row in refused_plan['refused'])


def test_l_engine_can_edit_a_writable_module_and_not_its_authority_file(fd_lab):
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    from mcp_server.diagnostics.uve_triage_store import sha256
    policy = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])
    _universal_adapter(fd_lab, 'fixture_loop_self', capabilities=['nodes'])
    _arm_loop_verifier(fd_lab, policy['accepted_gate_decisions'][0])
    writable = 'mcp_server/diagnostics/uve_fractal_universal.py'
    immutable = 'mcp_server/diagnostics/uve_fractal_execution.py'
    writable_path = fd_lab.path(writable)
    immutable_path = fd_lab.path(immutable)
    writable_path.parent.mkdir(parents=True, exist_ok=True)
    writable_path.write_text('module-before', encoding='utf-8')
    immutable_path.write_text('authority-before', encoding='utf-8')
    writable_next = fd_lab.path('config/loop_module_replacement.txt')
    immutable_next = fd_lab.path('config/loop_authority_module_replacement.txt')
    writable_next.write_text('module-after', encoding='utf-8')
    immutable_next.write_text('authority-after', encoding='utf-8')
    plan = run_execution_loop(
        fd_lab, 'fixture_loop_self', {'run_id': 'self'}, [
            {'repair_claim': {'target_ref': writable, 'before_sha256': sha256(writable_path.read_bytes()), 'replacement_ref': 'config/loop_module_replacement.txt'}},
            {'repair_claim': {'target_ref': immutable, 'before_sha256': sha256(immutable_path.read_bytes()), 'replacement_ref': 'config/loop_authority_module_replacement.txt'}},
        ],
        occurred_at='2026-12-14T23:50:00+00:00', project_id=EventCase(fd_lab).project)
    assert writable_path.read_text(encoding='utf-8') == 'module-after'
    assert immutable_path.read_text(encoding='utf-8') == 'authority-before'
    assert any(row['reason'] == 'authority_expansion_refused' for row in plan['refused'])


def test_l_resume_restores_an_open_cycle_and_continues_the_queue(fd_lab):
    import base64
    from mcp_server.diagnostics.uve_fractal_execution import run_execution_loop
    from mcp_server.diagnostics.uve_triage_store import sha256, stable_id
    policy = fd_lab.document(fd_lab.policy('fractal_discovery_ref')['execution_loop_policy_ref'])
    assert policy['snapshot_byte_encoding'] == 'base64'
    _universal_adapter(fd_lab, 'fixture_loop_resume', capabilities=['nodes'])
    _arm_loop_verifier(fd_lab, policy['accepted_gate_decisions'][0])
    dirty_ref, _digest = _loop_subject(fd_lab, 'loop_dirty.txt', 'original-bytes')
    fd_lab.path(dirty_ref).write_text('dirty-bytes', encoding='utf-8')
    pending = _loop_claim(fd_lab, 'loop_pending.txt', 'pending-before', 'pending-after')
    skipped = _loop_claim(fd_lab, 'loop_skipped.txt', 'skipped-before', 'skipped-after')
    producer = 'fixture_loop_resume'
    skipped_record = {'producer_ref': producer, 'repair_claim': skipped}
    snapshot = {
        'queue': [
            {'producer_ref': producer, 'repair_claim': pending},
            skipped_record,
        ],
        'processed': [stable_id(skipped_record)],
        'open_cycle': [{
            'target_ref': dirty_ref,
            'before_b64': base64.b64encode(b'original-bytes').decode('ascii'),
        }],
    }
    root = fd_lab.document(policy['report_output_root_ref'])['relative_path']
    fd_lab.path(root + '/' + policy['queue_snapshot_name']).parent.mkdir(parents=True, exist_ok=True)
    fd_lab.path(root + '/' + policy['queue_snapshot_name']).write_text(json.dumps(snapshot), encoding='utf-8')
    plan = run_execution_loop(
        fd_lab, producer, {'run_id': 'resume', policy['resume_field']: True}, [],
        occurred_at='2026-12-14T23:50:00+00:00', project_id=EventCase(fd_lab).project)
    assert fd_lab.path(dirty_ref).read_text(encoding='utf-8') == 'original-bytes'
    assert fd_lab.path(pending['target_ref']).read_text(encoding='utf-8') == 'pending-after'
    assert fd_lab.path(skipped['target_ref']).read_text(encoding='utf-8') == 'skipped-before'
    assert plan['termination_reason'] == 'repairs_verified'
    assert sha256(fd_lab.path(pending['target_ref']).read_bytes()) in {row['candidate_id'] for row in plan['applied']}
