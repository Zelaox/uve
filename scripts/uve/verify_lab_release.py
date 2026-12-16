"""Evaluate every whole-Lab release requirement using original scoped evidence."""
import argparse
import json
from pathlib import Path
import sys
import sqlite3
import subprocess

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from mcp_server.diagnostics.uve_triage_store import load_config
from mcp_server.diagnostics.uve_fractal_summary import verification_summary


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cutoff')
    parser.add_argument('--validation-limit',type=int)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args(argv)
    try:
        report=verification_summary(load_config(ROOT),cutoff=args.cutoff,validation_limit=args.validation_limit)
        result={'release_evaluation':report['release_evaluation'],'uve_status':report['overall_release_readiness'],
                'snapshot':report['snapshot'],'coverage_gaps':report['coverage_gaps']}
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error,subprocess.SubprocessError) as exc:
        result={'release_evaluation':None,'uve_status':'not_verified','coverage_gaps':[{'reason':str(exc),'error_class':type(exc).__name__}]}
    text=json.dumps(result,indent=2,ensure_ascii=False)+'\n'
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(text,encoding='utf-8')
    print(text)
    return 0 if result['uve_status']=='approved' else 1 if result['uve_status']=='rejected' else 2


if __name__=='__main__':
    raise SystemExit(main())
