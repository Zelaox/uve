# Native fractal discovery telemetry

This checkout stores **native** discovery events, entities and SQL views in the TRIAGE index (`uve_triage`). Manifests under `config/uve_fractal_discovery_*.json` define emit policy, lifecycle, metrics, verification slices, adapters, budgets, deduplication, execution-loop boundaries, and deployment. Adapters are registered in `config/uve_fractal_discovery_adapter_registry.json` and implemented as JSON contracts in `config/uve_fractal_discovery_adapters/`.

The advisor remains a separate writer: it records generation envelopes in a transactional `discovery_outbox` on its catalog database; the TRIAGE index owns ingest and the import cursor. Triage and bundle reducers cannot apply repairs. The optional execution loop is a different actor: it may write only paths allowed by `config/uve_fractal_discovery_execution_loop_policy.json`, refuses immutable authority files and permission expansion, and rolls back a cycle unless the post-repair receipt is an **accepted** gate decision from an **independent** evaluator.

`policy_budget` and `budget_dimension_unassigned` are never convergence. `emergence_criteria` stays empty until a criterion and evaluator are assigned; metric 16 then stays `unsupported`. Deduplicated observations keep every evidence reference. Confirmation requires a proof bound to `candidate_id`; a matching statement alone is insufficient.

Database paths are still owned by the lab database catalog (`config/lab_databases_manifest.json` when bound to AI Lab). Migrations `007`–`009` under `config/uve/uve_triage_migrations/` extend the TRIAGE schema.

## Commands

From this repository root (set `UVE_AI_LAB_ROOT` to this checkout if your binding expects it):

```powershell
python -B scripts/debug/collect_uve_discovery_metrics.py --mode native --write-report
python -B scripts/debug/collect_uve_discovery_metrics.py --mode native --session '<registered discovery session ID>'
python -B scripts/debug/collect_uve_discovery_metrics.py --mode compare
python -B scripts/debug/collect_uve_discovery_metrics.py --mode proxy
python -B scripts/debug/migrate_fractal_discovery.py
python -B scripts/uve/verify_fractal_discovery.py M0 M1 M2 M3 M4 M5 M6 M7 ALL
```

The collector defaults to **native** views and does not substitute proxy counts when a view is missing. Each metric records definition hash, snapshot, scope, origin, capture window, observed value, coverage, and reason refs. A complete bounded population may return zero; an undeclared global denominator returns `null` plus the observed lower bound. Exit code `2` means missing required verification or coverage; inspect `reason_refs` or `coverage_gaps`. Proxy and compare are explicit diagnostic modes and also return `2`. Successful metric collection does **not** approve a candidate or release.

Slice verification `verify_fractal_discovery.py` runs isolated fixture profiles and emits gate receipts under `logs/uve/fractal-discovery-verification/`. Profiles referenced only on a host workstation remain `not_verified` until supplied locally (see [setup](setup.md)).

## Sixteen native metrics

| # | Rubric | Notes |
|---|--------|--------|
| 1 | Generated candidates | Native generation rows, not probe volume |
| 2 | Unique candidates | Distinct candidate identities in scope |
| 3 | Discovery branches | Fractal branch entities |
| 4 | Sub-branches | Child branches |
| 5 | Maximum discovery depth | Graph depth in scope |
| 6 | Generated hypotheses | Lifecycle queue |
| 7 | Confirmed hypotheses | Confirmation contract + proof |
| 8 | Rejected hypotheses | Explicit rejection events |
| 9 | Unique findings | Often `indexed_subset` when sourced from TRIAGE fingerprints |
| 10 | Failure modes | Registered codes only; unknown stays visible in JSON |
| 11 | Repair candidates | Repair queue semantics |
| 12 | Verified repairs | Gate-bound resolutions |
| 13 | Pruned branches | Explicit prune reason |
| 14 | Open branches | Open graph state |
| 15 | Cross-project discoveries | Scope-aware |
| 16 | Emergent discoveries | `unsupported` until emergence criterion assigned |

Earlier **proxy** rollups (probe rows, gate fails, comparison `new`, and similar) are diagnostic only. Do not treat them as semantic discovery totals. Use `--mode proxy` or `--mode compare` when you need the historical contrast.

## Verification status (honest bounds)

Publishing this repository ships **code and manifests**, not your operator databases or release contracts. A fresh clone typically reports `verification_status: not_verified` and `collection_status: not_verified` for native metrics until migrations run against your TRIAGE database and scoped discovery sessions exist. AI Lab implementation evidence (M0–M7 slice gates, full fractal pytest suite) is maintained in the private Lab tree; rerun the commands above in your environment for current receipts.

See also [TRIAGE observability](triage-observability.md) for ingestion and queries.