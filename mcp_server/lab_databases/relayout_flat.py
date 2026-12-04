"""Move nested canonical SQLite files to flat data/Databases/ layout with integrity proof."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .layout import flat_canonical_relpath, load_layout_policy, validate_catalog_layout
from .migrate import _backup_root, _copy_triple, _integrity_ok, _sha256, _sqlite_backup
from .resolver import lab_root, load_catalog


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row(catalog: dict[str, Any], system_id: str) -> dict[str, Any]:
    for entry in catalog.get("systems") or []:
        if entry.get("system_id") == system_id:
            return dict(entry)
    raise KeyError(system_id)


def _update_canonical_relpath(root: Path, system_id: str, relpath: str) -> None:
    manifest_path = root / "config/lab_databases_manifest.json"
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in doc.get("systems") or []:
        if entry.get("system_id") == system_id:
            entry["canonical_database_relpath"] = relpath
            break
    else:
        raise KeyError(system_id)
    manifest_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    from . import resolver

    resolver.load_catalog.cache_clear()


def relayout_system(root: Path, system_id: str, *, dry_run: bool = True) -> dict[str, Any]:
    catalog = load_catalog(str(root))
    policy = load_layout_policy(root)
    row = _row(catalog, system_id)
    if row.get("reserved"):
        return {"system_id": system_id, "skipped": True, "reason": "reserved"}
    target_rel = flat_canonical_relpath(row, policy)
    current_rel = str(row["canonical_database_relpath"])
    src = (root / current_rel).resolve()
    dst = (root / target_rel).resolve()
    receipt: dict[str, Any] = {
        "system_id": system_id,
        "dry_run": dry_run,
        "from": current_rel,
        "to": target_rel,
        "started_at_utc": _utc_now(),
    }
    if current_rel == target_rel:
        receipt["skipped"] = True
        receipt["reason"] = "already_flat"
        return receipt
    if not src.is_file() and row.get("missing_db_policy_ref"):
        receipt["skipped_missing"] = True
        if not dry_run:
            _update_canonical_relpath(root, system_id, target_rel)
        receipt["finished_at_utc"] = _utc_now()
        return receipt
    if not src.is_file():
        raise FileNotFoundError(f"Source canonical database missing: {src}")

    snapshot_method = str(row.get("snapshot_method_ref") or "sqlite_backup")
    require_integrity = snapshot_method != "file_copy_triple"
    backup_dir = _backup_root(root) / "flat_relayout" / system_id / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    receipt["backup_dir"] = backup_dir.relative_to(root).as_posix() if not dry_run else None

    if dry_run:
        receipt["action"] = "would_relocate"
        receipt["source_bytes"] = src.stat().st_size
        receipt["finished_at_utc"] = _utc_now()
        return receipt

    backup_dir.mkdir(parents=True, exist_ok=True)
    snapshot = backup_dir / src.name
    if src.stat().st_size == 0:
        shutil.copy2(src, snapshot)
        if dst.exists():
            raise FileExistsError(f"Refusing overwrite: {dst}")
        _copy_triple(src, dst)
    elif snapshot_method == "file_copy_triple":
        _copy_triple(src, snapshot)
        if dst.exists():
            raise FileExistsError(f"Refusing overwrite: {dst}")
        _copy_triple(src, dst)
    else:
        _sqlite_backup(src, snapshot)
        _sqlite_backup(src, dst, require_integrity=require_integrity)

    if require_integrity and src.stat().st_size > 0:
        ok, detail = _integrity_ok(dst)
        if not ok:
            dst.unlink(missing_ok=True)
            raise RuntimeError(f"integrity_check failed on flat target: {detail}")

    receipt["source_sha256"] = _sha256(src)
    receipt["dest_sha256"] = _sha256(dst) if dst.is_file() else None
    receipt["integrity_ok"] = True

    archive = backup_dir / "pre_flat_source"
    archive.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(archive / src.name))
    for suffix in ("-wal", "-shm"):
        sibling = src.with_name(src.name + suffix)
        if sibling.is_file():
            shutil.move(str(sibling), str(archive / sibling.name))

    _update_canonical_relpath(root, system_id, target_rel)
    receipt["ok"] = True
    receipt["finished_at_utc"] = _utc_now()
    return receipt


def _nested_dir_has_database_files(path: Path) -> bool:
    suffixes = {".db", ".sqlite", ".sqlite3"}
    for entry in path.rglob("*"):
        if entry.is_file() and entry.suffix.lower() in suffixes:
            return True
    return False


def prune_empty_nested_dirs(root: Path, *, dry_run: bool = True) -> dict[str, Any]:
    policy = load_layout_policy(root)
    db_root = (root / str(policy["canonical_root_relpath"])).resolve()
    removed: list[str] = []
    if not db_root.is_dir():
        return {"ok": True, "removed": [], "dry_run": dry_run}
    for child in sorted(db_root.iterdir()):
        if not child.is_dir():
            continue
        if _nested_dir_has_database_files(child):
            continue
        rel = child.relative_to(root).as_posix()
        if dry_run:
            removed.append(rel)
            continue
        shutil.rmtree(child)
        removed.append(rel)
    return {"ok": True, "dry_run": dry_run, "removed": removed}


def relayout_all(root: Path | None = None, *, dry_run: bool = True, system_ids: list[str] | None = None) -> dict[str, Any]:
    base = lab_root(root)
    layout_check = validate_catalog_layout(base)
    catalog = load_catalog(str(base))
    order = system_ids or [str(s["system_id"]) for s in catalog.get("systems") or [] if not s.get("reserved")]
    results: list[dict[str, Any]] = []
    for sid in order:
        try:
            results.append(relayout_system(base, sid, dry_run=dry_run))
        except Exception as exc:  # noqa: BLE001
            results.append({"system_id": sid, "ok": False, "error": str(exc), "finished_at_utc": _utc_now()})
            break
    prune = prune_empty_nested_dirs(base, dry_run=dry_run)
    step_ok = all(
        r.get("ok") or r.get("skipped") or r.get("skipped_missing") or (dry_run and not r.get("error"))
        for r in results
    )
    return {
        "schema_version": "lab_databases_flat_relayout.v1",
        "dry_run": dry_run,
        "lab_root": str(base),
        "layout_validate_before": layout_check,
        "results": results,
        "prune_nested_dirs": prune,
        "layout_validate_after": validate_catalog_layout(base) if not dry_run and step_ok else None,
        "ok": step_ok and bool(prune.get("ok")),
    }