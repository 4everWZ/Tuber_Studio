"""Architecture reflection guard ensuring every configurable domain model field is declared in Control Plane specs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import BaseModel

from tuber_studio.core.live_plugins import GiftCatalogConfig, LivePluginSessionConfig
from tuber_studio.live.facade import (
    LIVE_INTERNAL_ONLY_FIELDS,
    DrawAndGuessRule,
    GameLivestreamRule,
    InteractiveRules,
    LiveControlProvider,
    LiveOptions,
    MusicSettings,
    RoastRadioRule,
    RundownPlan,
    Scene,
    SongRequestRule,
    SongRequestSettings,
    TurtleSoupRule,
)
from tuber_studio.live.session.rundown import DrawAndGuessFineSettings, TurtleSoupFineSettings
from tuber_studio.operations.facade import (
    OPERATIONS_INTERNAL_ONLY_FIELDS,
    BrowsingPolicy,
    DynamicsPolicy,
    IllustrationPolicy,
    MessagePolicy,
    OperationsControlProvider,
    OperationsPolicy,
)
from tuber_studio.persona.assets.meme_harvester import HarvesterConfigUpdate
from tuber_studio.persona.characters.embodiment import EmbodimentStatePatch, VisualSelfAnchorSettings
from tuber_studio.persona.characters.performance import Performance
from tuber_studio.persona.control_specs import (
    PERSONA_INTERNAL_ONLY_FIELDS,
    PersonaControlProvider,
)
from tuber_studio.persona.memory.observations import ObservationPolicy
from tuber_studio.persona.runtime.models import ObserverSettings


@dataclass(frozen=True)
class DomainCoverageSpec:
    """Modular coverage registration for a Control Plane domain (extend in P1/P2)."""

    domain: str
    provider_factory: Callable[[], Any]
    models: tuple[type[BaseModel], ...]
    internal_only_export: dict[str, str] | None = None


def _registered_domain_coverages() -> tuple[DomainCoverageSpec, ...]:
    """Return all registered domain model sets to audit (P1/P2 append operations & persona here)."""
    return (
        DomainCoverageSpec(
            domain="live",
            provider_factory=LiveControlProvider,
            models=(
                LiveOptions,
                Scene,
                MusicSettings,
                InteractiveRules,
                SongRequestRule,
                DrawAndGuessRule,
                TurtleSoupRule,
                RoastRadioRule,
                GameLivestreamRule,
                SongRequestSettings,
                DrawAndGuessFineSettings,
                TurtleSoupFineSettings,
                RundownPlan,
                LivePluginSessionConfig,
                GiftCatalogConfig,
            ),
            internal_only_export=LIVE_INTERNAL_ONLY_FIELDS,
        ),
        DomainCoverageSpec(
            domain="operations",
            provider_factory=OperationsControlProvider,
            models=(
                BrowsingPolicy,
                OperationsPolicy,
                MessagePolicy,
                DynamicsPolicy,
                IllustrationPolicy,
            ),
            internal_only_export=OPERATIONS_INTERNAL_ONLY_FIELDS,
        ),
        DomainCoverageSpec(
            domain="persona",
            provider_factory=PersonaControlProvider,
            models=(
                Performance,
                HarvesterConfigUpdate,
                EmbodimentStatePatch,
                VisualSelfAnchorSettings,
                ObservationPolicy,
                ObserverSettings,
            ),
            internal_only_export=PERSONA_INTERNAL_ONLY_FIELDS,
        ),
    )


def _is_auto_publish_field(name: str) -> bool:
    return name == "auto_send" or name == "auto_publish" or name.endswith("_auto_publish") or name.endswith("_auto_send")


def _bound_specs_by_model_field(specs: list[Any]) -> dict[str, Any]:
    bound: dict[str, Any] = {}
    for spec in specs:
        binding = getattr(spec, "model_binding", None)
        if not binding:
            continue
        bound[str(binding)] = spec
    return bound


@pytest.mark.parametrize("coverage", _registered_domain_coverages(), ids=lambda item: item.domain)
def test_control_plane_specs_well_formed(coverage: DomainCoverageSpec) -> None:
    provider = coverage.provider_factory()
    assert provider.domain == coverage.domain

    specs = list(provider.specs())
    assert specs, f"{coverage.domain} provider must declare at least one ControlFieldSpec"

    seen_targets: set[str] = set()
    for spec in specs:
        assert spec.domain == coverage.domain, f"{spec.target}: wrong domain {spec.domain!r}"
        assert spec.target and spec.target not in seen_targets, f"Duplicate or empty spec target: {spec.target!r}"
        seen_targets.add(spec.target)
        assert spec.risk_tier in {"T0", "T1", "T2"}, f"{spec.target}: invalid risk_tier {spec.risk_tier!r}"
        assert spec.title.strip(), f"{spec.target}: spec title must be non-empty"
        assert spec.allowed_scopes, f"{spec.target}: allowed_scopes must be non-empty"
        if spec.risk_tier == "T2":
            assert spec.settings_href.strip(), f"{spec.target}: T2 spec must provide settings_href"
        leaf = spec.target.rsplit(".", 1)[-1]
        if _is_auto_publish_field(leaf):
            assert spec.risk_tier == "T2", f"{spec.target}: auto-publish/send spec must be T2"


@pytest.mark.parametrize("coverage", _registered_domain_coverages(), ids=lambda item: item.domain)
def test_control_plane_model_field_coverage(coverage: DomainCoverageSpec) -> None:
    provider = coverage.provider_factory()
    specs = list(provider.specs())
    bound = _bound_specs_by_model_field(specs)
    internal_only = dict(provider.internal_only_fields())

    if coverage.internal_only_export is not None:
        assert internal_only == coverage.internal_only_export

    for key, rationale in internal_only.items():
        assert isinstance(rationale, str) and rationale.strip(), (
            f"{coverage.domain}: internal-only field {key!r} must have a non-empty rationale"
        )

    uncovered: list[str] = []
    bad_auto_publish: list[str] = []
    for model_cls in coverage.models:
        cls_name = model_cls.__name__
        for field_name in model_cls.model_fields:
            binding_key = f"{cls_name}.{field_name}"
            spec = bound.get(binding_key)
            if _is_auto_publish_field(field_name):
                if spec is None or spec.risk_tier != "T2":
                    bad_auto_publish.append(binding_key)
                continue
            if spec is None and binding_key not in internal_only:
                uncovered.append(binding_key)

    assert not uncovered, (
        f"{coverage.domain} Pydantic fields missing ControlFieldSpec(model_binding=...) "
        f"or INTERNAL_ONLY_FIELDS rationale: {uncovered}"
    )
    assert not bad_auto_publish, (
        f"{coverage.domain} auto-publish/auto-send fields must be bound as risk_tier='T2': {bad_auto_publish}"
    )
