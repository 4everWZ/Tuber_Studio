"""Generic queued source proof verification through the live plugin registry."""

from ...core.live_plugins import LIVE_SOURCE_PROOF_KEY


def validate_event_sources(host, event) -> bool:
    metadata = event.get("metadata") or {}
    proofs = [metadata[LIVE_SOURCE_PROOF_KEY]] if LIVE_SOURCE_PROOF_KEY in metadata else []
    for outcome in metadata.get("plugin_outcomes") or ():
        data = outcome.get("data") or {}
        if "source_proof" in data:
            proof = data["source_proof"]
            if not isinstance(proof, dict) or proof.get("plugin_id") != outcome.get("plugin_id"):
                return False
            proofs.append(proof)
    if not proofs:
        return True
    registry = getattr(host, "plugin_registry", None)
    validate = getattr(registry, "validate_source_proofs", None)
    if not callable(validate):
        return False
    try:
        return validate(host, proofs) is True
    except Exception:
        return False
