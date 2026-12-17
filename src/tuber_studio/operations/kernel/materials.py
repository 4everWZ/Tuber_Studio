"""Shared helpers for checking persisted source material availability."""

from .evidence import EvidenceUnavailable


def inspect_materials(evidence_store, material_keys):
    """Load available material payloads and count unavailable keys using allow_expired=True."""
    loaded, unavailable = [], 0
    for key in material_keys or []:
        try:
            loaded.append(evidence_store.load(key, allow_expired=True))
        except EvidenceUnavailable:
            unavailable += 1
    return loaded, unavailable


def unavailable_material_count(evidence_store, material_keys) -> int:
    """Count missing or unreadable source materials using the detail-view check."""
    return inspect_materials(evidence_store, material_keys)[1]
