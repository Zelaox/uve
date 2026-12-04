"""UVE meta probes for lab database catalog (manifest-driven entrypoints)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .resolver import catalog_system_ids, lab_root, load_catalog, resolve_path


def resolver_contract(lab: Path | None = None) -> dict[str, Any]:
    root = lab_root(lab)
    catalog = load_catalog(str(root))
    rows: list[dict[str, Any]] = []
    for sid in catalog_system_ids(root):
        row = next(s for s in catalog["systems"] if s["system_id"] == sid)
        if row.get("reserved"):
            continue
        probe_path = resolve_path(sid, root=root, purpose="probe")
        rows.append(
            {
                "system_id": sid,
                "migration_state": row.get("migration_state"),
                "expected": probe_path.relative_to(root).as_posix(),
                "exists": probe_path.is_file(),
            }
        )
    ok = True
    for item in rows:
        row = next(s for s in catalog["systems"] if s["system_id"] == item["system_id"])
        if not item["exists"] and not row.get("missing_db_policy_ref"):
            ok = False
    return {"ok": ok, "probe": "resolver_contract", "rows": rows}


def wal_orphan_audit(lab: Path | None = None) -> dict[str, Any]:
    root = lab_root(lab)
    catalog = load_catalog(str(root))
    orphans: list[dict[str, str]] = []
    for row in catalog.get("systems") or []:
        if row.get("reserved") or row.get("migration_state") == "legacy_only":
            continue
        for leg in row.get("legacy_compat_relpaths") or []:
            base = root / leg
            for suffix in ("-wal", "-shm"):
                orphan = base.with_name(base.name + suffix)
                if orphan.is_file():
                    orphans.append({"system_id": row["system_id"], "orphan": orphan.relative_to(root).as_posix()})
    return {"ok": not orphans, "probe": "wal_orphan_audit", "orphans": orphans}


def layout_flat_contract(lab: Path | None = None) -> dict[str, Any]:
    from .layout import validate_catalog_layout

    root = lab_root(lab)
    report = validate_catalog_layout(root)
    return {"ok": report["ok"], "probe": "layout_flat_contract", "report": report}


def manifest_reconcile(lab: Path | None = None) -> dict[str, Any]:
    import importlib.util

    root = lab_root(lab)
    module_path = root / "scripts" / "debug" / "inventory_lab_databases.py"
    spec = importlib.util.spec_from_file_location("inventory_lab_databases", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load inventory module: {module_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    report = mod.check_manifest(root)
    return {"ok": report["ok"], "probe": "manifest_reconcile", "report": report}


def integrity_smoke(lab: Path | None = None) -> dict[str, Any]:
    root = lab_root(lab)
    catalog = load_catalog(str(root))
    results: list[dict[str, Any]] = []
    for row in catalog.get("systems") or []:
        if row.get("reserved"):
            continue
        path = resolve_path(row["system_id"], root=root, purpose="probe")
        if not path.is_file() or path.stat().st_size == 0:
            continue
        if row.get("snapshot_method_ref") == "file_copy_triple":
            results.append({"system_id": row["system_id"], "integrity_check": "skipped_fts_copy_path"})
            continue
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            value = conn.execute("PRAGMA integrity_check").fetchone()[0]
            conn.close()
            results.append({"system_id": row["system_id"], "integrity_check": value})
        except sqlite3.Error as exc:
            results.append({"system_id": row["system_id"], "error": str(exc)})
    ok = all(
        r.get("integrity_check") in ("ok", "skipped_fts_copy_path")
        for r in results
        if "integrity_check" in r
    )
    return {"ok": ok, "probe": "integrity_smoke", "results": results}