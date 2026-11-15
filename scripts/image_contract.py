"""Credential-free build identity and conservative shared image capabilities.

The JSON catalog is the single source for CLI and Studio declarations. Its
verification field distinguishes implemented request fields from live evidence.
"""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

CONTRACT_VERSION = "1.0"
_CONTRACT_PATH = Path(__file__).resolve().parents[1] / "contracts/image-capabilities.v1.json"


@lru_cache(maxsize=1)
def _catalog() -> Dict[str, Any]:
    with _CONTRACT_PATH.open(encoding="utf-8") as handle:
        return json.load(handle)


def model_catalog() -> Dict[str, Dict[str, Any]]:
    """Compatibility catalog, derived from the same capability document."""
    rows = copy.deepcopy(_catalog()["models"])
    for row in rows.values():
        for field in ("aliases", "qualities", "resolutions"):
            row[field] = tuple(row.get(field) or ())
    return rows


def routing_defaults() -> Dict[str, Any]:
    """Return an isolated copy of the product's shared routing policy."""
    return copy.deepcopy(_catalog()["defaults"])


def _canonical_model(model: str) -> str:
    requested = str(model or "").strip()
    for name, row in _catalog()["models"].items():
        if requested.lower() in [name.lower()] + [a.lower() for a in row.get("aliases", [])]:
            return name
    return requested


def provider_capability(provider: str, model: str = "") -> Dict[str, Any]:
    provider = {"agy": "antigravity"}.get(provider, provider)
    document = _catalog()
    base = document["providers"].get(provider)
    selected = document["models"].get(_canonical_model(model)) if model else None
    if base is None or (model and (selected is None or provider not in selected.get("providers", []))):
        return {
            "max_reference_images": None, "max_outputs_per_call": None,
            "aspects": [], "qualities": [], "resolutions": [],
            "backgrounds": [], "output_formats": [], "supports_mask": None,
            "can_pin_model": None, "experimental": bool(base and base.get("experimental")),
            "studio_allowed": False,
            "lifecycle": {"status": "unknown", "reason": None, "replacement": None, "source": None, "date": None},
            "verification": {"status": "unknown", "source": None, "date": None, "real_generation_verified": False},
        }
    capability = copy.deepcopy(base)
    capability["qualities"] = list(selected.get("qualities", [])) if selected else []
    capability["resolutions"] = list(selected.get("resolutions", [])) if selected else []
    if selected:
        # Only explicitly supported model-level fields may override a transport.
        # A model cannot enable an otherwise unavailable Studio provider.
        for field in ("can_pin_model", "aspects", "max_reference_images", "output_formats"):
            if field in selected.get("capability_overrides", {}):
                capability[field] = copy.deepcopy(selected["capability_overrides"][field])
        capability["lifecycle"] = copy.deepcopy(selected.get("lifecycle", {"status": "active"}))
        capability["studio_allowed"] = bool(
            capability["studio_allowed"] and selected.get("studio_allowed", True)
            and capability["lifecycle"]["status"] == "active"
        )
        capability["verification"] = copy.deepcopy(selected.get("verification", capability["verification"]))
        for field in ("display_name", "model_selection", "model_wire", "image_family", "image_family_evidence", "model_transport"):
            if field in selected:
                capability[field] = copy.deepcopy(selected[field])
    return capability


def studio_model_rows() -> List[Dict[str, Any]]:
    rows = []
    for model, definition in _catalog()["models"].items():
        for provider in definition["providers"]:
            capability = provider_capability(provider, model)
            if capability["studio_allowed"]:
                rows.append({"model": model, "provider": provider, "aliases": list(definition.get("aliases", [])), **capability})
    return rows


def _git(package_root: Path, *args: str) -> Optional[str]:
    # A relocated package must not inherit whichever Git repository contains it.
    # Worktrees use a .git file, so accept either form of the local marker.
    if not (package_root / ".git").exists():
        return None
    try:
        result = subprocess.run(["git", "-C", str(package_root), *args], capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def build_identity(package_root: Path, version: str) -> Dict[str, Any]:
    root = Path(package_root)
    revision = _git(root, "rev-parse", "HEAD")
    branch = _git(root, "symbolic-ref", "--short", "HEAD") if revision else None
    status = _git(root, "status", "--porcelain", "--untracked-files=normal") if revision else None
    assets = []
    asset_root = root / "studio/client/assets"
    if asset_root.is_dir():
        for path in sorted(asset_root.iterdir()):
            if path.is_file() and path.name.startswith("index-") and path.suffix in {".js", ".css"}:
                assets.append({"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    client_build = {"assets": assets, "sha256": hashlib.sha256(json.dumps(assets, sort_keys=True).encode()).hexdigest()} if assets else None
    return {"version": version, "revision": revision, "channel": branch or "packaged", "contract_version": CONTRACT_VERSION, "client_build": client_build, "dirty": bool(status) if status is not None else None}
