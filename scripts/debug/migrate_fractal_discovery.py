"""Dry-run or apply the registered additive discovery schema with current UVE evidence."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from mcp_server.diagnostics.uve_triage_store import load_config
from mcp_server.diagnostics.uve_fractal_deploy import deploy


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run',action='store_true')
    mode.add_argument('--apply',action='store_true')
    parser.add_argument('--gate-receipt',type=Path)
    args=parser.parse_args(argv)
    if args.apply and args.gate_receipt is None:
        parser.error('--apply requires --gate-receipt for the current candidate')
    try:
        result=deploy(load_config(ROOT),gate_path=args.gate_receipt,dry_run=args.dry_run)
    except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
        result={'ok':False,'status':'not_verified','reason':str(exc)}
    print(json.dumps(result,indent=2,ensure_ascii=False))
    return 0 if result.get('dry_run') or result.get('ok') else 2


if __name__=='__main__':
    raise SystemExit(main())
