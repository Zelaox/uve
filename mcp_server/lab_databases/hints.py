"""Load and merge lab database meta-hint overlays (manifest refs only)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

BUNDLE_REL = "config/lab_databases_meta_hints_bundle.json"


def _read(root: Path, rel: str) -> dict[str, Any]:
    path = root / rel
    if not path.is_file():
        raise FileNotFoundError(rel)
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"Expected object manifest: {rel}")
    return doc


@lru_cache(maxsize=4)
def load_meta_hints_bundle(root: str) -> dict[str, Any]:
    return _read(Path(root), BUNDLE_REL)


def merge_mappings(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    keys = {row.get("lab_finding_code") for row in base.get("mappings") or []}
    merged = list(base.get("mappings") or [])
    for row in overlay.get("mappings") or []:
        code = row.get("lab_finding_code")
        if code in keys:
            continue
        merged.append(row)
        if code:
            keys.add(code)
    out = dict(base)
    out["mappings"] = merged
    return out


def merge_steps(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    keys = {row.get("step_id") for row in base.get("steps") or []}
    merged = list(base.get("steps") or [])
    for row in overlay.get("steps") or []:
        sid = row.get("step_id")
        if sid in keys:
            continue
        merged.append(row)
        if sid:
            keys.add(sid)
    out = dict(base)
    out["steps"] = merged
    return out


def merge_expansion_hints(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    base_hints = dict(base.get("hints") or {})
    extra = dict(overlay.get("hints") or {})
    for key, values in extra.items():
        current = list(base_hints.get(key) or [])
        for v in values:
            if v not in current:
                current.append(v)
        base_hints[key] = current
    out = dict(base)
    out["hints"] = base_hints
    return out


def classification_map_with_overlays(repo_root: Path, base_map: dict[str, Any]) -> dict[str, Any]:
    bundle = load_meta_hints_bundle(str(repo_root))
    overlay = _read(repo_root, "config/lab_databases_classification_map_overlay.json")
    return merge_mappings(base_map, overlay)


def next_step_catalog_with_overlays(repo_root: Path, base_catalog: dict[str, Any]) -> dict[str, Any]:
    overlay = _read(repo_root, "config/lab_databases_next_step_catalog_overlay.json")
    return merge_steps(base_catalog, overlay)