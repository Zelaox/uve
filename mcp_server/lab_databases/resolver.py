"""Resolve SQLite paths from config/lab_databases_manifest.json — no inline DB paths."""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Mapping

Purpose = Literal["writer", "reader", "probe", "canonical"]

CATALOG_REL = "config/lab_databases_manifest.json"
EXPECTED_POLICY_REL = "config/lab_databases_expected_path_policy.json"
DEFAULT_EXPECTED_POLICY_REF = "config/lab_databases_expected_path_policy.json"


def lab_root(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    for key in ("UVE_AI_LAB_ROOT", "PROJECT_ROOT"):
        value = os.environ.get(key)
        if value:
            return Path(value).resolve()
    here = Path(__file__).resolve()
    candidate = here.parents[2]
    if (candidate / CATALOG_REL).is_file():
        return candidate
    raise FileNotFoundError(
        "Lab root not found: set UVE_AI_LAB_ROOT or PROJECT_ROOT, or run from AI Lab repo"
    )


def _read_json(root: Path, relative: str) -> dict[str, Any]:
    path = (root / relative).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Missing manifest: {relative}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Manifest must be an object: {relative}")
    return data


@lru_cache(maxsize=8)
def load_catalog(root: str) -> dict[str, Any]:
    doc = _read_json(Path(root), CATALOG_REL)
    if doc.get("schema_version") != "lab_databases_catalog.v1":
        raise ValueError("Unsupported lab_databases catalog schema_version")
    return doc


@lru_cache(maxsize=8)
def load_expected_path_policy(root: str, policy_ref: str) -> dict[str, Any]:
    doc = _read_json(Path(root), policy_ref)
    if doc.get("schema_version") != "lab_databases_expected_path.v1":
        raise ValueError("Unsupported expected path policy schema_version")
    return doc


def _row(catalog: Mapping[str, Any], system_id: str) -> dict[str, Any]:
    systems = catalog.get("systems") or []
    for entry in systems:
        if entry.get("system_id") == system_id:
            return dict(entry)
    raise KeyError(f"Unknown lab database system_id: {system_id}")


def _legacy_primary(row: Mapping[str, Any]) -> str:
    legacy = row.get("legacy_compat_relpaths") or []
    if not legacy:
        raise ValueError(f"system_id={row.get('system_id')}: legacy_compat_relpaths required")
    return str(legacy[0])


def _relpath_for_purpose(
    row: Mapping[str, Any],
    policy: Mapping[str, Any],
    purpose: Purpose,
) -> str:
    state = str(row.get("migration_state") or "legacy_only")
    if purpose == "canonical":
        return str(row["canonical_database_relpath"])
    if purpose == "writer":
        if state == "legacy_only":
            return _legacy_primary(row)
        return str(row["canonical_database_relpath"])
    by_state = policy.get("probe_relpath_by_migration_state") or {}
    if purpose == "probe":
        key = by_state.get(state)
        if key == "legacy_compat_primary":
            return _legacy_primary(row)
        if key == "canonical_primary":
            return str(row["canonical_database_relpath"])
        raise ValueError(f"probe path rule missing for migration_state={state}")
    # reader: same as probe during migration windows
    if state == "legacy_only":
        return _legacy_primary(row)
    return str(row["canonical_database_relpath"])


def resolve_path(
    system_id: str,
    *,
    root: Path | None = None,
    purpose: Purpose = "reader",
) -> Path:
    base = lab_root(root)
    catalog = load_catalog(str(base))
    row = _row(catalog, system_id)
    policy_ref = str(row.get("expected_path_policy_ref") or DEFAULT_EXPECTED_POLICY_REF)
    policy = load_expected_path_policy(str(base), policy_ref)
    rel = _relpath_for_purpose(row, policy, purpose)
    resolved = (base / rel).resolve()
    if not resolved.is_relative_to(base.resolve()):
        raise ValueError(f"Resolved database path escapes lab root: {rel}")
    return resolved


def resolve_database_file(
    system_id: str,
    *,
    root: Path | None = None,
    purpose: Purpose = "reader",
) -> Path:
    return resolve_path(system_id, root=root, purpose=purpose)


def catalog_system_ids(root: Path | None = None) -> list[str]:
    catalog = load_catalog(str(lab_root(root)))
    return [str(s["system_id"]) for s in catalog.get("systems") or []]