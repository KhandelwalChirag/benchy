"""Freeze and disclose declared upstream suite exclusions.

Upstream exclusions have no trials. Their original evidence is pinned at
registration and exported separately from the run's trial artifacts.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from benchy.artifacts import ArtifactStore
from benchy.hashing import canonical_json
from benchy.kernel.core.suite_evidence import suite_coverage

_MAX_EVIDENCE_BYTES = 8 * 1024 * 1024
_CREDENTIAL = re.compile(rb"(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|"
                         rb"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|"
                         rb"-----BEGIN [A-Z ]*PRIVATE KEY-----)")


def freeze_suite_evidence(
    root: Path, manifest: dict[str, Any], store: Any, counted_task_ids: list[str]
) -> dict[str, Any]:
    """Capture validated evidence bytes before the source directory can change."""
    counted = set(counted_task_ids)
    if len(counted) != manifest["counted"] or len(counted) != len(counted_task_ids):
        raise ValueError("invalid suite manifest: counted task IDs changed during registration")
    known_secrets = {value.encode() for key, value in os.environ.items()
                     if len(value) >= 8 and re.search(r"(?:KEY|TOKEN|PASSWORD|SECRET)", key, re.I)}
    for endpoint in store.list_endpoints():
        value = store.settings.api_key_for(endpoint.api_key_ref)
        if len(value) >= 8:
            known_secrets.add(value.encode())
    records = []
    blobs = []
    ids: set[str] = set()
    for entry in manifest.get("excluded", []):
        task_id = entry["task_id"]
        if task_id in ids or task_id in counted:
            raise ValueError("invalid suite manifest: duplicate or counted excluded task id")
        ids.add(task_id)
        evidence = entry["evidence"]
        path = (root / evidence["path"]).resolve()
        if not path.is_relative_to(root.resolve()) or not path.is_file():
            raise ValueError("suite exclusion evidence must stay inside the suite directory")
        with path.open("rb") as stream:
            data = stream.read(_MAX_EVIDENCE_BYTES + 1)
        if len(data) > _MAX_EVIDENCE_BYTES:
            raise ValueError("suite exclusion evidence exceeds the size limit")
        if hashlib.sha256(data).hexdigest() != evidence["sha256"]:
            raise ValueError("suite exclusion evidence changed during registration")
        metadata = canonical_json(entry).encode()
        if _CREDENTIAL.search(data) or _CREDENTIAL.search(metadata) or any(
            value in data or value in metadata for value in known_secrets
        ):
            raise ValueError("suite exclusion evidence contains a credential")
        blobs.append(data)
        records.append({"task_id": task_id, "class": entry["class"], "reason": entry["reason"],
                        "evidence": {"path": evidence["path"], "sha256": evidence["sha256"],
                                     "size": len(data)}})
    artifacts = ArtifactStore(store.settings)
    for entry, data in zip(records, blobs):
        artifacts.put_bytes(data, entry["evidence"]["path"])
    return {"schema_version": 1, "counted": manifest["counted"],
            "counted_task_ids": sorted(counted_task_ids), "excluded": records}


def public_suite_evidence(provenance: dict[str, Any]) -> dict[str, Any] | None:
    upstream = provenance.get("upstream_suite")
    if not isinstance(upstream, dict):
        return None
    return dict(upstream)


def evidence_bytes(entry: dict[str, Any], artifacts: ArtifactStore) -> bytes:
    evidence = entry["evidence"]
    data = artifacts.get_bytes(evidence["sha256"])
    if hashlib.sha256(data).hexdigest() != evidence["sha256"] or len(data) != evidence["size"]:
        raise ValueError("frozen suite evidence digest mismatch")
    return data


def public_benchmark(data: dict[str, Any]) -> dict[str, Any]:
    provenance = dict(data.get("provenance") or {})
    upstream = public_suite_evidence(provenance)
    if upstream is not None:
        provenance["upstream_suite"] = upstream
    return {**data, "provenance": provenance}


