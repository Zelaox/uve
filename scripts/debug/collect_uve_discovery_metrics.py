"""Collect UVE/TRIAGE discovery & candidate metrics from the canonical triage index."""

from __future__ import annotations



import argparse

import json

import sqlite3

import sys

from datetime import datetime, timezone

from pathlib import Path



ROOT = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(ROOT))



from mcp_server.diagnostics.uve_triage_store import load_config, open_store, utc_now





def _engine_hypothesis_count(lab_root: Path) -> tuple[int, int]:

    total = 0

    files = 0

    incidents = lab_root / "logs" / "debug" / "incidents"

    for path in incidents.glob("triage_engine*.json"):

        files += 1

        payload = json.loads(path.read_text(encoding="utf-8"))

        total += sum(

            1

            for item in payload.get("lab_findings") or []

            if item.get("certainty") == "hypothesis"

        )

    return total, files





def _cross_project_count(db) -> int:

    count = 0

    for (raw,) in db.execute("SELECT affected_projects_json FROM error_summaries"):

        try:

            projects = json.loads(raw or "[]")

        except json.JSONDecodeError:

            continue

        if isinstance(projects, list) and len(set(projects)) > 1:

            count += 1

    return count





def _parent_chain_depth(db) -> int:

    rows = db.execute(

        "SELECT run_id, parent_run_id FROM runs WHERE parent_run_id IS NOT NULL"

    ).fetchall()

    parent_map = {run_id: parent_id for run_id, parent_id in rows}

    depth = 0



    def walk(run_id: str, seen: set[str] | None = None) -> int:

        if seen is None:

            seen = set()

        if run_id in seen:

            return 0

        seen.add(run_id)

        parent = parent_map.get(run_id)

        if not parent:

            return 0

        return 1 + walk(parent, seen)



    for run_id in parent_map:

        depth = max(depth, walk(run_id))

    return depth





def collect_proxy(lab_root: Path | None = None) -> dict:

    config = load_config(lab_root)

    engine_hypotheses, engine_files = _engine_hypothesis_count(config.root)



    with open_store(config, readonly=True) as db:

        probe_results = db.execute("SELECT COUNT(*) FROM probe_results").fetchone()[0]

        proposals = db.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]

        unique_subjects = db.execute(

            "SELECT COUNT(DISTINCT subject_identity_hash) FROM probe_results "

            "WHERE subject_identity_hash IS NOT NULL"

        ).fetchone()[0]

        run_links = db.execute("SELECT COUNT(*) FROM run_links").fetchone()[0]

        sub_branches = db.execute(

            "SELECT COUNT(*) FROM runs WHERE parent_run_id IS NOT NULL"

        ).fetchone()[0]

        max_depth = _parent_chain_depth(db)

        likely_hyp = db.execute(

            "SELECT COUNT(*) FROM error_summaries "

            "WHERE likely_cause_hypothesis IS NOT NULL AND TRIM(likely_cause_hypothesis) != ''"

        ).fetchone()[0]

        resolutions = db.execute("SELECT COUNT(*) FROM resolution_links").fetchone()[0]

        rejected_probes = db.execute(

            "SELECT COUNT(*) FROM probe_results WHERE outcome IN ('fail', 'failed', 'rejected')"

        ).fetchone()[0]

        rejected_gates = db.execute(

            "SELECT COUNT(*) FROM gate_links WHERE decision IN ('rejected', 'fail', 'failed')"

        ).fetchone()[0]

        unique_findings = db.execute(

            "SELECT COUNT(DISTINCT finding_fingerprint) FROM findings"

        ).fetchone()[0]

        failure_modes = db.execute(

            "SELECT COUNT(DISTINCT diagnostic_code) FROM findings"

        ).fetchone()[0]

        verified_cmp = db.execute(

            "SELECT COUNT(*) FROM run_comparison_items "

            "WHERE lifecycle_status_after = 'resolved' AND linked_gate_receipt_ref IS NOT NULL"

        ).fetchone()[0]

        pruned = db.execute(

            "SELECT COUNT(*) FROM run_comparison_items WHERE category = 'not_observed'"

        ).fetchone()[0]

        open_branches = db.execute(

            "SELECT COUNT(*) FROM error_summaries "

            "WHERE lifecycle_status IN ('new', 'investigating')"

        ).fetchone()[0]

        cross_project = _cross_project_count(db)

        emergent = db.execute(

            "SELECT COUNT(*) FROM run_comparison_items WHERE category = 'new'"

        ).fetchone()[0]

        lifecycle = dict(

            db.execute(

                "SELECT lifecycle_status, COUNT(*) FROM error_summaries GROUP BY lifecycle_status"

            ).fetchall()

        )

        top_failure_modes = [

            dict(row)

            for row in db.execute(

                "SELECT diagnostic_code, total_occurrences FROM error_summaries "

                "ORDER BY total_occurrences DESC"

            )

        ]



    return {

        "schema": "uve_triage_discovery_metrics.v2",

        "mode": "proxy",

        "verification_status": "proxy_not_verified",

        "semantic_metrics_authority": "docs/plans/native_fractal_discovery_telemetry_20261211/plan.MD",

        "observed_at": utc_now(),

        "db_path": str(config.database),

        "metrics_proxy": {

            "1_generated_candidates": probe_results + proposals,

            "2_unique_candidates": unique_subjects,

            "3_discovery_branches": run_links,

            "4_sub_branches": sub_branches,

            "5_max_discovery_depth": max_depth,

            "6_generated_hypotheses": engine_hypotheses + likely_hyp,

            "7_confirmed_hypotheses": resolutions,

            "8_rejected_hypotheses": rejected_probes + rejected_gates,

            "9_unique_findings": unique_findings,

            "10_failure_modes": failure_modes,

            "11_repair_candidates": proposals,

            "12_verified_repairs": resolutions + verified_cmp,

            "13_pruned_branches": pruned,

            "14_open_branches": open_branches,

            "15_cross_project_discoveries": cross_project,

            "16_emergent_discoveries": emergent,

        },

        "metrics": {},

        "detail": {

            "probe_results": probe_results,

            "proposals": proposals,

            "engine_hypothesis_rows": engine_hypotheses,

            "engine_hypothesis_files": engine_files,

            "lifecycle": lifecycle,

            "top_failure_modes": top_failure_modes,

        },

    }





def collect(lab_root=None, *, mode='native', project=None, session_id=None, start=None, end=None, origin='native', environment=None):
    from mcp_server.diagnostics.uve_fractal_metrics import native_metrics
    config = load_config(lab_root)
    if mode == 'proxy':
        return collect_proxy(lab_root)
    native = native_metrics(config, project=project, session_id=session_id, start=start, end=end, origin=origin, environment=environment)
    if mode == 'native':
        return native
    if mode != 'compare':
        raise ValueError('Unknown collection mode')
    return {'mode':'compare', 'verification_status':'not_verified', 'native':native,
            'proxy':collect_proxy(lab_root), 'authority_limit':'Separate populations and definitions; proxy never substitutes for native.'}


def main(argv=None, lab_root=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('native','proxy','compare'), default='native')
    parser.add_argument('--project')
    parser.add_argument('--environment')
    parser.add_argument('--session')
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--origin', choices=('native','historical_reconstructed'), default='native')
    parser.add_argument('--write-report', action='store_true')
    args = parser.parse_args(argv)
    try:
        payload = collect(lab_root,mode=args.mode,project=args.project,session_id=args.session,start=args.start,end=args.end,origin=args.origin,environment=args.environment)
    except (OSError,ValueError,KeyError,sqlite3.Error) as exc:
        payload = {'mode':args.mode,'verification_status':'not_verified','collection_status':'not_verified','reason_refs':[str(exc)]}
    text = json.dumps(payload,indent=2,ensure_ascii=False)
    print(text)
    if args.write_report:
        config = load_config(lab_root)
        report_root=config.document(config.document(config.policy('ingest_ref')['bridge_ref'])['report_output_root_ref'])['relative_path']
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        out=config.path(report_root)/('uve_discovery_metrics_'+stamp+'.json')
        out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(text+'\n',encoding='utf-8')
    if args.mode != 'native':
        print('proxy_not_verified: proxy is an explicit diagnostic population',file=sys.stderr)
        return 2
    return 0 if payload.get('collection_status')=='complete_for_declared_supported_metrics' else 2


if __name__ == '__main__':
    raise SystemExit(main())
