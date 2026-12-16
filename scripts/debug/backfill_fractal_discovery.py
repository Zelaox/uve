"""Review or explicitly replay hash-bound historical semantic events."""
import argparse
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from mcp_server.diagnostics.uve_triage_store import load_config
from mcp_server.diagnostics.uve_fractal_backfill import backfill


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,action='append',required=True)
    parser.add_argument('--root-kind',choices=('lab','pipeline'),default='lab')
    parser.add_argument('--expected-sha256',action='append')
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run',action='store_true')
    mode.add_argument('--apply',action='store_true')
    args=parser.parse_args(argv)
    if args.apply and (args.expected_sha256 is None or len(args.expected_sha256)!=len(args.source)):
        parser.error('--apply requires one --expected-sha256 per --source')
    result=backfill(load_config(ROOT),args.source,root_kind=args.root_kind,expected_hashes=args.expected_sha256,apply=args.apply)
    print(json.dumps(result,indent=2,ensure_ascii=False))
    return 0 if result['ok'] else 2


if __name__=='__main__':
    raise SystemExit(main())
