"""Relocate catalog SQLite rows to canonical paths (manifest-driven)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .resolver import lab_root, load_catalog


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(root: Path, rel: str) -> dict[str, Any]:
    path = root / rel
    return json.loads(path.read_text(encoding="utf-8"))


def _backup_root(root: Path) -> Path:
    policy = _load_json(root, "config/lab_databases_compat_policy.json")
    backup_ref = policy["backup_root_ref"]
    doc = _load_json(root, backup_ref)
    return root / doc["backup_root_relative_from_lab"]


def _row(catalog: dict[str, Any], system_id: str) -> dict[str, Any]:
    for entry in catalog.get("systems") or []:
        if entry.get("system_id") == system_id:
            return dict(entry)
    raise KeyError(system_id)


def _integrity_ok(path: Path) -> tuple[bool, str]:
    probe = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        row = probe.execute("PRAGMA integrity_check").fetchone()
        if row is None:
            return False, "no integrity_check row"
        return row[0] == "ok", str(row[0])
    finally:
        probe.close()


def _sqlite_backup(src: Path, dst: Path, *, require_integrity: bool = True) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(f"Refusing to overwrite existing canonical file: {dst}")
    src_uri = src.resolve().as_uri()
    src_conn = sqlite3.connect(f"{src_uri}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.execute("PRAGMA busy_timeout=60000")
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        src_conn.close()
        dst_conn.close()
    if require_integrity:
        ok, detail = _integrity_ok(dst)
        if not ok:
            raise RuntimeError(f"integrity_check failed on {dst}: {detail}")


def _copy_triple(src: Path, dst: Path) -> list[str]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(f"Refusing to overwrite existing canonical file: {dst}")
    copied: list[str] = []
    shutil.copy2(src, dst)
    copied.append(dst.name)
    for suffix in ("-wal", "-shm"):
        sibling = src.with_name(src.name + suffix)
        if sibling.is_file():
            target = dst.with_name(dst.name + suffix)
            shutil.copy2(sibling, target)
            copied.append(target.name)
    return copied


def _archive_legacy(root: Path, legacy: Path, backup_dir: Path) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if legacy.is_file():
        archived = backup_dir / f"{legacy.name}.{stamp}.pre_stub"
        shutil.move(str(legacy), str(archived))
    for suffix in ("-wal", "-shm"):
        sibling = legacy.with_name(legacy.name + suffix)
        if sibling.is_file():
            archived = backup_dir / f"{sibling.name}.{stamp}.pre_stub"
            shutil.move(str(sibling), str(archived))


def _file_stub(root: Path, legacy: Path, canonical: Path) -> str:
    if not canonical.is_file():
        raise FileNotFoundError(f"Canonical database missing: {canonical}")
    backup_dir = _backup_root(root) / "stubs" / legacy.parent.relative_to(root).as_posix().replace("/", "_")
    _archive_legacy(root, legacy, backup_dir)
    try:
        os.symlink(canonical.resolve(), legacy, target_is_directory=False)
        return "symlink"
    except OSError:
        shutil.copy2(canonical, legacy)
        return "copy_stub"


def _set_migration_state(root: Path, system_id: str, state: str) -> None:
    manifest_path = root / "config/lab_databases_manifest.json"
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in doc.get("systems") or []:
        if entry.get("system_id") == system_id:
            entry["migration_state"] = state
            break
    else:
        raise KeyError(system_id)
    manifest_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    from . import resolver

    resolver.load_catalog.cache_clear()
    resolver.load_expected_path_policy.cache_clear()


def migrate_system(root: Path, system_id: str, *, skip_stub: bool = False) -> dict[str, Any]:
    catalog = load_catalog(str(root))
    row = _row(catalog, system_id)
    if row.get("reserved"):
        raise ValueError(f"system_id {system_id} is reserved")
    if row.get("migration_state") == "canonical":
        return {"system_id": system_id, "skipped": True, "reason": "already_canonical"}
    legacy_paths = row.get("legacy_compat_relpaths") or []
    if not legacy_paths:
        raise ValueError(f"{system_id}: no legacy_compat_relpaths")
    legacy = (root / legacy_paths[0]).resolve()
    canonical = (root / row["canonical_database_relpath"]).resolve()
    receipt: dict[str, Any] = {
        "system_id": system_id,
        "started_at_utc": _utc_now(),
        "legacy": legacy.relative_to(root).as_posix(),
        "canonical": canonical.relative_to(root).as_posix(),
    }
    backup_dir = _backup_root(root) / system_id / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir.mkdir(parents=True, exist_ok=True)

    if not legacy.is_file() and row.get("missing_db_policy_ref"):
        receipt["skipped_missing_source"] = True
        _set_migration_state(root, system_id, "canonical")
        receipt["migration_state"] = "canonical"
        receipt["finished_at_utc"] = _utc_now()
        return receipt

    if not legacy.is_file():
        raise FileNotFoundError(f"Legacy database missing: {legacy}")

    snapshot_method = str(row.get("snapshot_method_ref") or "sqlite_backup")
    require_integrity = snapshot_method != "file_copy_triple"
    snapshot_before = backup_dir / legacy.name

    if legacy.stat().st_size == 0:
        shutil.copy2(legacy, snapshot_before)
        _copy_triple(legacy, canonical)
    elif snapshot_method == "file_copy_triple":
        _copy_triple(legacy, snapshot_before)
        _copy_triple(legacy, canonical)
    else:
        _sqlite_backup(legacy, snapshot_before)
        _sqlite_backup(legacy, canonical, require_integrity=require_integrity)
    receipt["snapshot_method"] = snapshot_method
    receipt["backup_sha256"] = _sha256(snapshot_before)
    receipt["canonical_sha256"] = _sha256(canonical)

    _set_migration_state(root, system_id, "canonical")
    receipt["migration_state"] = "canonical"
    if not skip_stub:
        receipt["stub_method"] = _file_stub(root, legacy, canonical)
    receipt["finished_at_utc"] = _utc_now()
    receipt["ok"] = True
    return receipt


def migrate_all(root: Path | None = None, *, system_ids: list[str] | None = None) -> dict[str, Any]:
    base = lab_root(root)
    catalog = load_catalog(str(base))
    order = system_ids or [str(s["system_id"]) for s in catalog.get("systems") or [] if not s.get("reserved")]
    results: list[dict[str, Any]] = []
    for sid in order:
        if _row(catalog, sid).get("migration_state") == "canonical":
            results.append({"system_id": sid, "skipped": True, "reason": "already_canonical"})
            continue
        try:
            results.append(migrate_system(base, sid))
        except Exception as exc:  # noqa: BLE001 - migration receipt must capture failure
            results.append({"system_id": sid, "ok": False, "error": str(exc), "finished_at_utc": _utc_now()})
            break
    return {
        "schema_version": "lab_databases_migration_execute.v1",
        "lab_root": str(base),
        "results": results,
        "ok": all(r.get("ok") or r.get("skipped") for r in results),
    }