"""Architecture reflection guard ensuring every configurable domain model field is declared in Control Plane specs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_args

import pytest
from pydantic import BaseModel, TypeAdapter

from tuber_studio.agent.control import ControlRegistry, SystemControlProvider
from tuber_studio.agent.control.reasoning.control_specs import ReasoningPolicy
from tuber_studio.agent.heartbeat import HeartbeatPolicy
from tuber_studio.agent.skills import StageOrPublishVideoArgs, VideoProductionPolicy
from tuber_studio.agent.skills.remotion_patches import VideoPlanPatch, VideoPolicyPatch
from tuber_studio.agent.skills.remotion_video import VideoScriptPlan
from tuber_studio.agent.social.models import SocialAccess, SocialPolicy
from tuber_studio.agent.voice.policy import PrivateCallPolicy
from tuber_studio.core.control_plane import ControlDomain
from tuber_studio.core.live_plugins import GiftCatalogConfig, LivePluginSessionConfig
from tuber_studio.infra.media.cache import CachePolicy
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
from tuber_studio.live.replay.models import ReplayPolicy
from tuber_studio.live.session.rundown import DrawAndGuessFineSettings, TurtleSoupFineSettings
from tuber_studio.operations.facade import (
    OPERATIONS_INTERNAL_ONLY_FIELDS,
    BrowsingPolicy,
    DynamicsPolicy,
    IllustrationPolicy,
    MessagePolicy,
    OperationScheduleCreate,
    OperationScheduleUpdate,
    OperationsControlProvider,
    OperationsPolicy,
)
from tuber_studio.operations.kernel.closeouts import OperationCloseoutConfig
from tuber_studio.operations.kernel.overrides import is_operation_t2_key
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
    """Models owned by each registered control domain."""

    domain: str
    provider_factory: Callable[[], Any]
    models: tuple[type[BaseModel], ...]
    internal_only_export: dict[str, str] | None = None


def _registered_domain_coverages() -> tuple[DomainCoverageSpec, ...]:
    return (
        DomainCoverageSpec(
            domain="system",
            provider_factory=SystemControlProvider,
            models=(HeartbeatPolicy, PrivateCallPolicy, VideoProductionPolicy, CachePolicy, ReplayPolicy,
                    SocialAccess, SocialPolicy, ReasoningPolicy),
        ),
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


# Independent acceptance criteria, including modes/actions whose names do not imply risk.
_PROTECTED_TARGETS = {
    "operations": {
        "browsing.top_level_auto_publish": "BrowsingPolicy.top_level_auto_publish",
        "browsing.reply_auto_publish": "BrowsingPolicy.reply_auto_publish",
        "browsing.owner_mention_auto_publish": "BrowsingPolicy.owner_mention_auto_publish",
        "browsing.comment_like_auto_publish": "BrowsingPolicy.comment_like_auto_publish",
        "browsing.comment_dislike_auto_publish": "BrowsingPolicy.comment_dislike_auto_publish",
        "browsing.video_like_auto_publish": "BrowsingPolicy.video_like_auto_publish",
        "browsing.video_fav_auto_publish": "BrowsingPolicy.video_fav_auto_publish",
        "browsing.video_coin_auto_publish": "BrowsingPolicy.video_coin_auto_publish",
        "browsing.dynamic_like_auto_publish": "BrowsingPolicy.dynamic_like_auto_publish",
        "messages.auto_send": "MessagePolicy.auto_send",
        "dynamics.auto_publish": "DynamicsPolicy.auto_publish",
    },
    "system": {
        "system.video.publish_mode": "VideoProductionPolicy.publish_mode",
        "system.articles.auto_publish_enabled": "ArticlePolicy.auto_publish_enabled",
        "system.articles.submit": "Revision",
        "system.video.auto_publish_enabled": "VideoProductionPolicy.auto_publish_enabled",
        "system.video.submit": StageOrPublishVideoArgs.__name__,
        "system.cache.clear": None,
        "system.social.channels": "SocialPolicy.channels",
        "system.social.studio_incoming_calls": "SocialPolicy.studio_incoming_calls",
        "system.social.owner_commands": "SocialAccess.owner_commands",
        "system.social.approval_confirmations": "SocialAccess.approval_confirmations",
        "system.social.proactive_media": "SocialAccess.proactive_media",
        "system.social.incoming_calls": "SocialAccess.incoming_calls",
        "system.social.mode": "SocialAccess.mode",
        "system.social.capabilities": "SocialAccess.capabilities",
        "system.social.login": None,
        "system.social.logout": None,
        "system.social.owner": None,
        "system.social.link": None,
        "system.social.share": None,
        "system.social.send": None,
        "system.social.override": None,
        "system.social.approval_dispatch": None,
        "system.replay.cleanup": None,
        "system.replay.protect": None,
        "system.provider_credentials": None,
        "system.gateway_endpoint": None,
        "system.bilibili_login": None,
        "system.owner_binding": None,
        "system.database_cleanup": "HistoryRequest",
        "system.backup_rotation": "BackupRequest",
        "system.memory_master_switch": None,
        "system.history_master_switch": None,
    },
}


def test_audit_covers_all_registered_control_domains_and_protected_boundaries():
    registry = ControlRegistry()
    expected = {item.domain for item in _registered_domain_coverages()}
    assert expected == set(registry.domains()) == set(get_args(ControlDomain))
    for domain, targets in _PROTECTED_TARGETS.items():
        provider = registry.provider(domain)
        for target, binding in targets.items():
            spec = registry.spec_for(domain, target)
            assert spec is not None and spec.model_binding == binding, target
            assert spec.risk_tier == provider.resolve_risk_tier(target) == "T2", target
            assert spec.allowed_scopes == ["persistent"] and spec.settings_href, target
            if domain == "operations":
                assert is_operation_t2_key(target) and is_operation_t2_key(binding.split(".")[1])
    for spec in registry.catalog(["operations"]):
        if spec.risk_tier == "T2":
            assert is_operation_t2_key(spec.target)


def test_schedule_creation_and_closeout_bind_nested_fields_and_all_mode_values():
    provider = OperationsControlProvider()
    spec = next(field for field in provider.specs() if field.target == "schedules.create")
    assert spec.model_binding == OperationScheduleCreate.__name__
    properties = spec.value_schema["properties"]
    assert set(properties) == set(OperationScheduleCreate.model_fields)
    for model in (OperationScheduleCreate, OperationScheduleUpdate):
        assert "OperationCloseoutConfig" in model.model_json_schema()["$defs"]
    closeout = properties["closeout"]["properties"]
    assert set(closeout) == set(OperationCloseoutConfig.model_fields)
    for name, field in closeout.items():
        assert field["x-model-binding"] == f"OperationCloseoutConfig.{name}"
    for name, protected in (("dynamic_mode", "automatic"), ("video_mode", "automatic_publish")):
        risks = closeout[name]["x-risk-by-value"]
        assert set(risks) == set(closeout[name]["enum"])
        assert {mode for mode, tier in risks.items() if tier == "T2"} == {protected}
        for mode, tier in risks.items():
            assert provider.resolve_risk_tier("schedules.create", {"closeout": {name: mode}}) == tier


def test_video_workbench_fields_match_domain_and_do_not_expose_submission_on_plan_edits():
    assert set(VideoPolicyPatch.model_fields) == set(VideoProductionPolicy.model_fields)
    assert set(VideoPlanPatch.model_fields) == set(VideoScriptPlan.model_fields) - {"aspect_ratio"}
    for patch, model in ((VideoPolicyPatch, VideoProductionPolicy), (VideoPlanPatch, VideoScriptPlan)):
        for name, field in patch.model_fields.items():
            assert not field.is_required() and field.default is None
            if name not in {"scenes", "sources"}:  # validated with the active plugin registry
                expected = model.model_fields[name].rebuild_annotation() | None
                assert TypeAdapter(field.rebuild_annotation()).json_schema() == TypeAdapter(expected).json_schema()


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
    for model_cls in coverage.models:
        cls_name = model_cls.__name__
        for field_name in model_cls.model_fields:
            binding_key = f"{cls_name}.{field_name}"
            spec = bound.get(binding_key)
            if coverage.domain == "system" and spec:
                assert spec.read_only == (binding_key not in {
                    "VideoProductionPolicy.default_narration_speed",
                    "ReasoningPolicy.chat_effort",
                    "ReasoningPolicy.subagent_effort",
                    "SocialPolicy.preferred_contact_channel",
                })
                expected_scopes = (
                    ["persistent", "session"]
                    if binding_key == "SocialPolicy.preferred_contact_channel"
                    else ["persistent"]
                )
                assert spec.allowed_scopes == expected_scopes
                assert spec.value_schema == TypeAdapter(model_cls.model_fields[field_name].rebuild_annotation()).json_schema()
            if spec is None and binding_key not in internal_only:
                uncovered.append(binding_key)

    assert not uncovered, (
        f"{coverage.domain} Pydantic fields missing ControlFieldSpec(model_binding=...) "
        f"or INTERNAL_ONLY_FIELDS rationale: {uncovered}"
    )
