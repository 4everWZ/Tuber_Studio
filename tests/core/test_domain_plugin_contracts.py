"""Unit tests for L0 domain plugin contracts (channel, observation, meme, image, video, skill)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tuber_studio.core.channel_plugins import (
    BUILTIN_VISUAL_CHANNEL_PROFILES,
    ChannelPlugin,
    ChannelPluginRegistry,
    VisualChannelProfile,
)
from tuber_studio.core.image_plugins import (
    AdapterRef,
    ImageBackendPlugin,
    ImageCapabilities,
    ImageGenerationRequest,
    ImageJobReceipt,
    VisualPlan,
    VisualSlot,
)
from tuber_studio.core.meme_plugins import MemeCandidate, MemePullResult, MemeSourcePlugin
from tuber_studio.core.observations import (
    ObservationContext,
    ObservationItem,
    ObservationSourcePlugin,
)
from tuber_studio.core.plugins import PluginHealth, PluginMeta
from tuber_studio.core.skill_plugins import SkillPlugin
from tuber_studio.core.video_plugins import (
    ASPECT_PRESETS,
    AspectPreset,
    VideoAudioPackPlugin,
    VideoMediaSlotPlugin,
    VideoTemplateManifest,
    VideoTemplatePlugin,
)


def test_builtin_visual_channel_profiles_and_registry_resolution() -> None:
    assert set(BUILTIN_VISUAL_CHANNEL_PROFILES) == {
        "owner_chat",
        "bilibili_dynamic",
        "bilibili_comment",
        "bilibili_dm",
        "daily_digest",
        "code_video",
    }

    owner_chat = BUILTIN_VISUAL_CHANNEL_PROFILES["owner_chat"]
    assert owner_chat.latency_budget == "fast_preferred"
    assert owner_chat.deferred_generation_allowed is True
    assert owner_chat.delivery_style == "separate_message"
    assert owner_chat.max_attachments == 1
    assert owner_chat.allowed_meme_scopes == ["all_channels", "interaction_only"]
    assert owner_chat.meme_send_rate_cap == 0

    dynamic = BUILTIN_VISUAL_CHANNEL_PROFILES["bilibili_dynamic"]
    assert dynamic.latency_budget == "async_ok"
    assert dynamic.delivery_style == "bundled"
    assert dynamic.max_attachments == 9
    assert dynamic.allowed_meme_scopes == ["all_channels"]
    assert dynamic.supports_comment_card is True
    assert dynamic.supports_evidence_plus_reaction is True
    assert dynamic.default_aspect_ratio == "3:4"

    code_video = BUILTIN_VISUAL_CHANNEL_PROFILES["code_video"]
    assert code_video.allowed_meme_scopes == ["all_channels"]
    assert code_video.default_aspect_ratio == "16:9"

    class _CustomChannelPlugin:
        meta = PluginMeta(id="owner_chat", domain="channel", name="Owner Chat Override")

        def visual_profile(self) -> VisualChannelProfile:
            return VisualChannelProfile(
                channel_id="owner_chat",
                platform="studio",
                latency_budget="instant_only",
                deferred_generation_allowed=False,
                delivery_style="bundled",
                max_attachments=2,
            )

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id="owner_chat", domain="channel", enabled=True, status="ready")

    plugin = _CustomChannelPlugin()
    assert isinstance(plugin, ChannelPlugin)

    reg = ChannelPluginRegistry()
    assert reg.resolve_visual_profile("bilibili_dynamic").max_attachments == 9

    reg.register(plugin)
    assert reg.resolve_visual_profile("owner_chat").latency_budget == "instant_only"
    reg.set_enabled("owner_chat", False)
    assert reg.resolve_visual_profile("owner_chat").latency_budget == "fast_preferred"

    with pytest.raises(ValueError, match="Unknown visual channel profile"):
        reg.resolve_visual_profile("nonexistent_channel")


@pytest.mark.asyncio
async def test_observation_item_fictional_invariant_and_protocol() -> None:
    factual_kinds = (
        "system_evolution",
        "official_release",
        "watched_video_highlight",
        "own_post_followup",
        "operator_drop",
    )
    for kind in factual_kinds:
        item = ObservationItem(
            id=f"obs_{kind}",
            source_plugin_id="git_log",
            kind=kind,  # type: ignore[arg-type]
            scope="owner",
            fictional=False,
            title="Real event",
            plain_fact="Something factual happened",
            self_relevance=0.8,
            novelty=0.6,
            dedup_key=f"dedup:{kind}",
            occurred_at=1000.0,
            observed_at=1001.0,
        )
        assert item.fictional is False

        with pytest.raises(ValidationError):
            ObservationItem(
                id=f"bad_{kind}",
                source_plugin_id="git_log",
                kind=kind,  # type: ignore[arg-type]
                scope="owner",
                fictional=True,
                title="Invalid",
                plain_fact="Factual kind cannot be fictional",
                self_relevance=0.5,
                novelty=0.5,
                dedup_key=f"bad:{kind}",
                occurred_at=1000.0,
                observed_at=1001.0,
            )

    with pytest.raises(ValidationError):
        ObservationItem(
            id="story_missing_flag",
            source_plugin_id="story_gen",
            kind="fictional_story",
            scope="public",
            fictional=False,
            title="Story",
            plain_fact="A short fictional daydream",
            self_relevance=0.4,
            novelty=0.9,
            dedup_key="story:1",
            occurred_at=1000.0,
            observed_at=1001.0,
        )

    story = ObservationItem(
        id="story_ok",
        source_plugin_id="story_gen",
        kind="fictional_story",
        scope="public",
        fictional=True,
        title="Story",
        plain_fact="A short fictional daydream",
        self_relevance=0.4,
        novelty=0.9,
        surface_policy="digest_only",
        dedup_key="story:1",
        occurred_at=1000.0,
        observed_at=1001.0,
    )
    assert story.fictional is True

    class _DummyObsSource:
        meta = PluginMeta(id="git_log", domain="observation", name="Git Log")

        async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
            return [story]

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id="git_log", domain="observation", enabled=True, status="ready")

    src = _DummyObsSource()
    assert isinstance(src, ObservationSourcePlugin)
    collected = await src.collect(ObservationContext(character_id="whale"))
    assert len(collected) == 1


@pytest.mark.asyncio
async def test_meme_candidate_and_source_protocol() -> None:
    cand = MemeCandidate(
        source_plugin_id="local_pack",
        external_ref="pack/whale_smile.png",
        title="Whale Smile",
        raw_tags=["开心", "比心"],
        usage_scope="interaction_only",
        tag_mode="vlm_enrich",
        style="chibi_reaction",
    )
    assert cand.tag_mode == "vlm_enrich"

    with pytest.raises(ValidationError):
        MemeCandidate(source_plugin_id="local_pack", usage_scope="all_channels")

    class _DummyMemeSource:
        meta = PluginMeta(id="local_pack", domain="meme_source", name="Local Pack")
        mode = "pull"

        async def pull(self, source_cfg: dict[str, Any], *, cursor: str | None = None) -> MemePullResult:
            return MemePullResult(items=[cand], next_cursor="c2", has_more=True)

        def normalize_push(self, payload: dict[str, Any]) -> list[MemeCandidate]:
            return [cand]

    src = _DummyMemeSource()
    assert isinstance(src, MemeSourcePlugin)
    res = await src.pull({})
    assert res.next_cursor == "c2"
    assert len(src.normalize_push({})) == 1


@pytest.mark.asyncio
async def test_image_backend_and_visual_plan_invariants() -> None:
    # Valid plans: evidence + reaction, single illustration, single text_only.
    evidence_slot = VisualSlot(role="evidence", source_kind="comment_card", asset_id="ev1")
    reaction_slot = VisualSlot(role="reaction", source_kind="gallery", asset_id="m1", variant="q")
    illustration_slot = VisualSlot(
        role="illustration",
        source_kind="generated",
        prompt="whale reading a book",
        adapters=[AdapterRef(id="whale_q", scale=0.85)],
    )
    text_slot = VisualSlot(role="text_only", source_kind="text_only", caption_text="plain text")

    p1 = VisualPlan(channel_id="bilibili_dynamic", slots=[evidence_slot, reaction_slot], gallery_fit="strong")
    assert len(p1.slots) == 2
    p2 = VisualPlan(channel_id="bilibili_dynamic", slots=[illustration_slot], gallery_fit="none")
    assert p2.slots[0].role == "illustration"
    p3 = VisualPlan(channel_id="owner_chat", slots=[text_slot])
    assert p3.slots[0].role == "text_only"

    # (a) >=2 reaction slots forbidden.
    with pytest.raises(ValidationError, match="reaction"):
        VisualPlan(channel_id="bilibili_dynamic", slots=[reaction_slot, reaction_slot])

    # (b) mixing illustration with reaction forbidden.
    with pytest.raises(ValidationError, match="illustration"):
        VisualPlan(channel_id="bilibili_dynamic", slots=[illustration_slot, reaction_slot])

    # (c) text_only must be the only slot.
    with pytest.raises(ValidationError, match="text_only"):
        VisualPlan(channel_id="owner_chat", slots=[text_slot, evidence_slot])

    class _DummyImageBackend:
        meta = PluginMeta(id="local_flux", domain="image_backend", name="Local Flux")

        def capabilities(self) -> ImageCapabilities:
            return ImageCapabilities(
                backend_id="local_flux", base_model="flux-dev", supported_sizes=["1024x1024"]
            )

        async def submit_job(self, req: ImageGenerationRequest) -> ImageJobReceipt:
            return ImageJobReceipt(job_id="job-1", backend_id="local_flux", status="queued")

        async def poll_job(self, job_id: str) -> ImageJobReceipt:
            return ImageJobReceipt(job_id=job_id, backend_id="local_flux", status="succeeded")

        async def fetch_result(self, job_id: str) -> bytes:
            return b"PNG"

        async def cancel_job(self, job_id: str) -> bool:
            return True

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id="local_flux", domain="image_backend", enabled=True, status="ready")

    backend = _DummyImageBackend()
    assert isinstance(backend, ImageBackendPlugin)
    receipt = await backend.submit_job(ImageGenerationRequest(prompt="test"))
    assert receipt.job_id == "job-1"


@pytest.mark.asyncio
async def test_video_and_skill_plugin_protocols() -> None:
    assert ASPECT_PRESETS["landscape_1080p"].width == 1920
    assert ASPECT_PRESETS["landscape_1080p"].height == 1080
    assert ASPECT_PRESETS["landscape_1080p"].aspect_ratio == "16:9"
    assert ASPECT_PRESETS["landscape_720p"].width == 1280
    assert ASPECT_PRESETS["landscape_720p"].height == 720
    assert ASPECT_PRESETS["vertical_1080p"].width == 1080
    assert ASPECT_PRESETS["vertical_1080p"].height == 1920
    assert ASPECT_PRESETS["vertical_1080p"].aspect_ratio == "9:16"

    tpl_manifest = VideoTemplateManifest(
        id="code_explain",
        name="Code Explain",
        composition_id="CodeExplainComp",
        required_slots=["cover_image"],
    )

    class _DummyTemplate:
        meta = PluginMeta(id="code_explain", domain="video_template", name="Code Explain")
        manifest = tpl_manifest

        def build_props(self, context: dict[str, Any], *, preset: AspectPreset) -> dict[str, Any]:
            return {"width": preset.width, "height": preset.height, **context}

        def health(self) -> PluginHealth:
            return PluginHealth(
                plugin_id="code_explain", domain="video_template", enabled=True, status="ready"
            )

    class _DummyMediaSlot:
        meta = PluginMeta(id="screenshot_slot", domain="video_media_slot", name="Screenshot Slot")
        slot_kind = "screenshot"

        async def resolve_media(self, request: dict[str, Any]) -> dict[str, Any]:
            return {"path": "frame.png"}

    class _DummyAudioPack:
        meta = PluginMeta(id="lofi_pack", domain="video_audio_pack", name="Lofi Pack")

        def list_tracks(self) -> list[dict[str, Any]]:
            return [{"id": "track_1", "title": "Chill"}]

        def resolve_track(self, track_id: str) -> dict[str, Any] | None:
            return {"id": track_id} if track_id == "track_1" else None

    class _DummySkill:
        meta = PluginMeta(id="web_research", domain="skill", name="Web Research")

        def tool_names(self) -> tuple[str, ...]:
            return ("search_web", "fetch_page")

        def register_tools(self, task_runtime: Any) -> None:
            task_runtime.append("registered")

        def health(self) -> PluginHealth:
            return PluginHealth(plugin_id="web_research", domain="skill", enabled=True, status="ready")

    assert isinstance(_DummyTemplate(), VideoTemplatePlugin)
    assert isinstance(_DummyMediaSlot(), VideoMediaSlotPlugin)
    assert isinstance(_DummyAudioPack(), VideoAudioPackPlugin)
    skill = _DummySkill()
    assert isinstance(skill, SkillPlugin)
    runtime_log: list[str] = []
    skill.register_tools(runtime_log)
    assert runtime_log == ["registered"]
