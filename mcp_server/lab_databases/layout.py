"""Flat catalog layout validation and target relpath derivation (manifest-driven)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .resolver import CATALOG_REL, _read_json, lab_root, load_catalog

LAYOUT_POLICY_REL = "config/lab_databases_layout_policy.json"


def load_layout_policy(root: Path | None = None) -> dict[str, Any]:
    base = lab_root(root)
    doc = _read_json(base, LAYOUT_POLICY_REL)
    if doc.get("schema_version") != "lab_databases_layout.v1":
        raise ValueError("Unsupported lab_databases layout policy schema_version")
    if doc.get("layout_mode") != "flat":
        raise ValueError("Only flat layout_mode is supported")
    return doc


def flat_canonical_relpath(row: Mapping[str, Any], policy: Mapping[str, Any]) -> str:
    pattern = str(policy["canonical_relpath_pattern"])
    root_rel = str(policy["canonical_root_relpath"])
    system_id = str(row["system_id"])
    filename = str(row["filename"])
    return pattern.format(
        canonical_root_relpath=root_rel,
        system_id=system_id,
        filename=filename,
    )


def _segment_count_under_root(relpath: str, root_rel: str) -> int:
    if not relpath.startswith(root_rel + "/"):
        raise ValueError(f"canonical path not under {root_rel}: {relpath}")
    tail = relpath[len(root_rel) + 1 :]
    if not tail:
        raise ValueError(f"canonical path is root only: {relpath}")
    return len(tail.split("/"))


def validate_catalog_layout(root: Path | None = None) -> dict[str, Any]:
    base = lab_root(root)
    policy = load_layout_policy(base)
    catalog = load_catalog(str(base))
    root_rel = str(policy["canonical_root_relpath"])
    max_segments = int(policy["canonical_relpath_segment_count_max"])
    errors: list[str] = []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in catalog.get("systems") or []:
        if row.get("reserved") and row.get("missing_db_policy_ref"):
            continue
        sid = str(row.get("system_id") or "")
        canonical = str(row.get("canonical_database_relpath") or "")
        expected = flat_canonical_relpath(row, policy)
        seg = _segment_count_under_root(canonical, root_rel) if canonical else 0
        ok = canonical == expected and seg <= max_segments
        if canonical in seen:
            errors.append(f"duplicate canonical_database_relpath: {canonical}")
        seen.add(canonical)
        if not ok:
            errors.append(f"{sid}: expected {expected}, got {canonical} (segments={seg})")
        rows.append(
            {
                "system_id": sid,
                "canonical_database_relpath": canonical,
                "expected_flat_relpath": expected,
                "segment_count": seg,
                "ok": ok,
            }
        )
    return {
        "ok": not errors,
        "errors": errors,
        "layout_mode": policy.get("layout_mode"),
        "canonical_root_relpath": root_rel,
        "rows": rows,
    }