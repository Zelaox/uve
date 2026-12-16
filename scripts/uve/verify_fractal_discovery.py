"""Run registered semantic telemetry slice checks on the actual Lab candidate."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from mcp_server.diagnostics.uve_triage_store import load_config, json_text, sha256
from scripts.uve.verify_observability import unobserved_directories


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('slices', nargs='+')
    args = parser.parse_args()
    store = load_config(ROOT)
    telemetry = store.policy('fractal_discovery_ref')
    config = store.document(telemetry['verification_ref'])
    binding = store.policy('lab_binding_ref')
    pipeline = store.pipeline
    if not set(args.slices) <= set(config['slice_selectors']):
        parser.error('Unknown slice')
    out = store.path(config['ledger_relative'])
    out.mkdir(parents=True, exist_ok=True)
    identity = {'watch_globs':config['watch_globs'], 'ignore_globs':config['ignore_globs'] + unobserved_directories(ROOT, config['watch_globs'])}
    env = {**os.environ, binding['lab_root_env_key']:str(ROOT), 'PYTHONUTF8':'1', 'PYTHONDONTWRITEBYTECODE':'1', 'PYTHONPATH':str(ROOT)}
    for slice_id in args.slices:
        attempt = uuid.uuid4().hex
        command = out / (slice_id + '-' + attempt + '-command.json')
        profile = out / (slice_id + '-' + attempt + '-profile.json')
        command.write_text(json_text({'schema_version':'uve_command_probe.v1','argv':[
            '{python}','-B','-m','pytest','-q','-p','no:cacheprovider','--basetemp',str(out / (attempt + '-tmp')),
            *config['test_paths'], '-k',config['slice_selectors'][slice_id]],
            'timeout_seconds':config['timeout_seconds'],'expected_returncode':0}),encoding='utf-8')
        profile.write_text(json_text({'schema_version':'uve_project_profile.v1','project_id':config['project_id'],
            'environment':config['environment'],'project_root_ref':config['project_root_ref'],'acceptance_id':slice_id,
            'identity':identity,'command_probe_refs':{config['probe_id']:str(command)},'sync_issues_on_failure':False}),encoding='utf-8')
        probe = subprocess.run([sys.executable,'-B','-m','agent_training.uve.cli','probe','run','--profile',str(profile),
            '--probe',config['probe_id'],'--repair-actor-ref',config['actor_ref']],cwd=pipeline,env=env,capture_output=True,encoding='utf-8')
        receipt = json.loads(probe.stdout) if probe.stdout.strip() else {'verdict':'not_verified','observation':{'stderr':probe.stderr}}
        result = {'slice':slice_id,'probe_run_id':receipt.get('probe_run_id'),'verdict':receipt['verdict'],
            'subject_identity':receipt.get('subject_identity'),'profile':str(profile),'observation':receipt.get('observation'),
            'evaluator_binding_ref':store.spec['lab_binding_ref'], 'evaluator_binding_sha256':sha256(store.path(store.spec['lab_binding_ref']).read_bytes())}
        if not probe.returncode:
            evaluated = subprocess.run([sys.executable,'-B','-m','agent_training.uve.cli','gate','evaluate',
                '--gate',config['gate_id'],'--probe-run-id',receipt['probe_run_id'],'--repair-actor-ref',config['actor_ref'],
                '--evaluator-ref',binding['default_gate_evaluator_ref']],cwd=pipeline,env=env,capture_output=True,encoding='utf-8')
            result['gate'] = json.loads(evaluated.stdout) if evaluated.stdout.strip() else {'decision':'not_verified','stderr':evaluated.stderr}
        path=out/(slice_id+'-'+attempt+'.json')
        path.write_text(json.dumps(result,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')
        print(json_text({'slice':slice_id,'probe_run_id':result.get('probe_run_id'),'verdict':result['verdict'],
            'gate_decision':result.get('gate',{}).get('decision'),'receipt':str(path)}),flush=True)
        if probe.returncode or result.get('gate',{}).get('decision') != 'approved':
            print(json_text(result),flush=True)
            return probe.returncode or 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
