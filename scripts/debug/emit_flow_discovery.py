"""Explicit native deep-flow TRIAGE emission through the bound Lab adapter."""
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import sys
import uuid

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from mcp_server.diagnostics.uve_triage_store import load_config,sha256,stable_id
from mcp_server.diagnostics.uve_fractal_producers import triage_events
from mcp_server.diagnostics.uve_fractal_events import publish_export
from mcp_server.diagnostics.uve_triage_ingest import ingest


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--probe-receipt',type=Path,required=True)
    args=parser.parse_args()
    config=load_config(ROOT)
    sys.path.insert(0,str(config.pipeline))
    from agent_training.uve.bundle import resolve_log_dir
    from agent_training.uve.flow_replay import triage
    path=args.probe_receipt.resolve(strict=True)
    if path.parent!=(resolve_log_dir()/'probes').resolve():
        parser.error('Receipt must belong to the bound pipeline probe store')
    raw=path.read_bytes(); receipt=json.loads(raw)
    if path.stem!=receipt['probe_run_id']:
        parser.error('Probe filename/native identity mismatch')
    report=triage(receipt)
    report.update(generated_at=datetime.now(timezone.utc).isoformat(),project_id=receipt['subject_identity']['project_id'],
                  original_receipt_sha256=sha256(raw),original_receipt_ref=path.relative_to(config.pipeline).as_posix())
    attempt=uuid.uuid4().hex
    events,gaps=triage_events(config,'deep_flow',report,source_run_id=attempt,occurred_at=report['generated_at'],
        project_id=report['project_id'],subject_hash=receipt['subject_identity']['identity_sha256'],
        environment=receipt['subject_identity']['environment'],records=report.get('findings',[]))
    exported=publish_export(config,events,attempt,stable_id(events))
    result=ingest(config,batch_label='native-flow-discovery',source_types=['native_fractal_discovery_export'],selected_paths=[str(exported)])
    print(json.dumps({'status':'indexed' if result['integrity_check_ok'] and not gaps else 'not_verified','export':str(exported),
                      'emitter_gaps':gaps,'ingest':result},indent=2))
    return 0 if result['integrity_check_ok'] and not gaps else 2


if __name__=='__main__':
    raise SystemExit(main())
