"""Tiered context-aware VisualDirector integrating VisualChannelProfile, gallery search, and Embodiment."""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from ...core.channel_plugins import (
    BUILTIN_VISUAL_CHANNEL_PROFILES,
    ChannelPluginRegistry,
    VisualChannelProfile,
)
from ...core.image_plugins import (
    AdapterRef,
    GalleryFit,
    ImageBackendPlugin,
    ImageCapabilities,
    ImageGenerationRequest,
    VisualPlan,
    VisualRole,
    VisualSlot,
)
from .gallery_search import (
    OMIT,
    GalleryFtsIndex,
    _character_filter_terms,
    _cooldown_state,
    _normalize,
    _score,
    _terms,
    _texts,
    shortlist,
)
from .workstation_images import size_for_aspect_ratio

_CHANNEL_ALIAS_MAP: dict[str, str] = {
    "comment": "bilibili_comment",
    "comments": "bilibili_comment",
    "browsing": "bilibili_comment",
    "direct_message": "bilibili_dm",
    "messages": "bilibili_dm",
    "dm": "bilibili_dm",
    "dynamic": "bilibili_dynamic",
    "dynamics": "bilibili_dynamic",
    "video_asset": "code_video",
}


def canonical_visual_channel_id(channel_id: str) -> str:
    """Normalize internal channel aliases into canonical `VisualChannelProfile` IDs."""
    cleaned = str(channel_id or "").strip()
    return _CHANNEL_ALIAS_MAP.get(cleaned, cleaned)


def filter_gallery_candidates(
    items: Iterable[Mapping[str, Any]],
    profile: VisualChannelProfile,
    *,
    excluded_asset_ids: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Filter gallery assets against a channel profile's scopes, MIME types, and byte cap."""
    allowed_scopes = set(profile.allowed_meme_scopes)
    allowed_mimes = {str(m).lower() for m in profile.allowed_mimes}
    max_bytes = int(profile.max_bytes)
    filtered: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        asset_id = str(raw.get("asset_id") or "").strip()
        if not asset_id or asset_id in excluded_asset_ids:
            continue
        if not raw.get("enabled", True) or raw.get("missing", False):
            continue
        scope = str(raw.get("usage_scope") or "all_channels")
        if allowed_scopes and scope not in allowed_scopes:
            continue
        mime = str(raw.get("mime_type") or "").lower()
        if allowed_mimes and mime and mime not in allowed_mimes:
            continue
        size_bytes = int(raw.get("bytes") or 0)
        if max_bytes > 0 and size_bytes > max_bytes:
            continue
        filtered.append(dict(raw))
    return filtered


def check_meme_rate_cap(
    store: Any,
    profile: VisualChannelProfile,
    *,
    character_id: str = "",
    account_id: str = "",
    now: float | None = None,
) -> tuple[bool, int]:
    """Return `(allowed, recent_count)` enforcing `profile.meme_send_rate_cap` over 24h."""
    cap = int(profile.meme_send_rate_cap)
    if cap <= 0 or store is None or getattr(store, "db", None) is None:
        return True, 0
    if not store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meme_usage_log'"):
        return True, 0
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - 86400.0
    clauses = ["channel=?", "used_at>=?"]
    params: list[Any] = [profile.channel_id, cutoff]
    if character_id:
        clauses.append("character_id=?")
        params.append(character_id)
    if account_id:
        clauses.append("account_id=?")
        params.append(account_id)
    row = store.one(
        f"SELECT COUNT(*) AS cnt FROM meme_usage_log WHERE {' AND '.join(clauses)}",
        tuple(params),
    )
    count = int(row["cnt"] or 0) if row else 0
    return count < cap, count


def score_gallery_candidates(
    items: Sequence[Mapping[str, Any]] | Iterable[Mapping[str, Any]],
    draft: str,
    context: Any,
    *,
    character: Mapping[str, Any] | None = None,
    store: Any = None,
    channel: str = "",
    session_key: str = "",
    account_id: str = "",
    character_id: str = "",
    now: float | None = None,
) -> tuple[list[dict[str, Any]], GalleryFit]:
    """Rank eligible gallery candidates via FTS5+cooldown and classify top `gallery_fit`."""
    item_list = [dict(item) for item in items]
    if not item_list:
        return [], "none"

    candidates = shortlist(
        item_list,
        draft,
        context,
        character=character,
        store=store,
        channel=channel,
        session_key=session_key,
        account_id=account_id,
        character_id=character_id,
        now=now,
    )
    if not candidates:
        return [], "none"

    exact_names, char_terms = _character_filter_terms(character)
    omit = OMIT | char_terms
    body_text = _normalize(str(draft or "")[:6000])
    content_text = _normalize("\n".join(_texts(context))[:8000])
    body = (body_text, _terms(body_text, omit=omit))
    content = (content_text, _terms(content_text, omit=omit))

    _, channel_counts = _cooldown_state(store, session_key=session_key, channel=channel,
                                       account_id=account_id, character_id=character_id, now=now)
    bm25_scores: dict[str, float] = {}
    if store is not None and getattr(store, "db", None) is not None:
        fts = GalleryFtsIndex(store)
        if fts.fts5_available:
            combined_query = f"{body_text}\n{content_text}".strip()
            bm25_scores = fts.query_bm25(combined_query, omit=omit, limit=24)

    top = candidates[0]
    aid = str(top.get("asset_id") or "")
    raw_score = _score(
        top,
        body,
        content,
        omit=omit,
        exact_names=exact_names,
        bm25_score=bm25_scores.get(aid, 0.0),
    )
    repeat_cnt = channel_counts.get(aid, 0)
    decayed = raw_score * (0.45**repeat_cnt) if repeat_cnt > 0 else raw_score

    if decayed >= 12.0:
        fit: GalleryFit = "strong"
    elif decayed >= 5.0:
        fit = "moderate"
    elif decayed > 0.0:
        fit = "weak"
    else:
        fit = "none"
    return candidates, fit


def _prepend_triggers(prompt: str, trigger_words: Sequence[str]) -> str:
    clean_prompt = str(prompt or "").strip()
    clean_triggers = [str(w).strip() for w in trigger_words if isinstance(w, str) and w.strip()]
    if not clean_triggers:
        return clean_prompt
    lower_prompt = clean_prompt.casefold()
    missing = [w for w in clean_triggers if w.casefold() not in lower_prompt]
    if not missing:
        return clean_prompt
    prefix = ", ".join(missing)
    return f"{prefix}, {clean_prompt}" if clean_prompt else prefix


class VisualDirector:
    """Context-aware tiered visual planner decoupling channels from concrete backends."""

    def __init__(
        self,
        *,
        channel_registry: ChannelPluginRegistry | None = None,
        embodiment: Any = None,
        catalog: Any = None,
        store: Any = None,
        image_backend: ImageBackendPlugin | None = None,
        plugins: Any = None,
    ) -> None:
        self.channel_registry = channel_registry
        self.embodiment = embodiment
        self.catalog = catalog
        self.store = store
        self.image_backend = image_backend
        self.plugins = plugins

    def resolve_profile(self, channel_id: str) -> VisualChannelProfile:
        canonical = canonical_visual_channel_id(channel_id)
        if self.channel_registry is not None:
            return self.channel_registry.resolve_visual_profile(canonical)
        if self.plugins is not None and callable(getattr(self.plugins, "get_registry", None)):
            reg = self.plugins.get_registry("channel")
            if isinstance(reg, ChannelPluginRegistry):
                return reg.resolve_visual_profile(canonical)
        profile = BUILTIN_VISUAL_CHANNEL_PROFILES.get(canonical)
        if profile is not None:
            return profile.model_copy(deep=True)
        raise ValueError(f"Unknown visual channel profile: {channel_id!r}")

    def resolve_image_backend(self) -> ImageBackendPlugin | None:
        if self.image_backend is not None:
            return self.image_backend
        if self.plugins is not None and callable(getattr(self.plugins, "get_registry", None)):
            reg = self.plugins.get_registry("image_backend")
            if reg is not None and callable(getattr(reg, "enabled_plugins", None)):
                for plugin in reg.enabled_plugins():
                    if isinstance(plugin, ImageBackendPlugin):
                        return plugin
        return None

    def resolve_capabilities(self) -> ImageCapabilities | None:
        backend = self.resolve_image_backend()
        if backend is None:
            return None
        if self.plugins is not None and callable(getattr(self.plugins, "get_registry", None)):
            reg = self.plugins.get_registry("image_backend")
            pid = getattr(getattr(backend, "meta", None), "id", None)
            if reg is not None and pid and callable(getattr(reg, "run_isolated", None)):
                outcome = reg.run_isolated(pid, backend.capabilities)
                if outcome.ok and outcome.result is not None:
                    return ImageCapabilities.model_validate(outcome.result)
                return None
        try:
            return ImageCapabilities.model_validate(backend.capabilities())
        except Exception:
            return None

    def _build_generated_slot(
        self,
        *,
        role: Literal["reaction", "illustration"],
        character_id: str,
        profile: VisualChannelProfile,
        capabilities: ImageCapabilities | None,
        preferred_variant: Literal["q", "mature"] | None,
        prompt: str,
        aspect_ratio: str | None,
    ) -> VisualSlot:
        target_variant: Literal["q", "mature"] = "q" if role == "reaction" else (preferred_variant or "mature")
        available_adapters = list(capabilities.adapters) if capabilities is not None else []
        binding: dict[str, Any] = {}
        if self.embodiment is not None and callable(getattr(self.embodiment, "resolve_visual_binding", None)):
            try:
                binding = self.embodiment.resolve_visual_binding(
                    character_id,
                    form=None if (role == "illustration" and preferred_variant is None) else target_variant,
                    available_adapters=available_adapters,
                )
            except (KeyError, LookupError, ValueError):
                binding = {}

        resolved_variant: Literal["q", "mature"] = (
            binding["form"] if binding.get("form") in ("q", "mature") else target_variant
        )
        adapters = [
            AdapterRef(id=str(item["id"]), scale=float(item.get("scale", 0.85)))
            for item in (binding.get("adapters") or ())
            if isinstance(item, Mapping) and item.get("id")
        ]
        triggers = [str(w) for w in (binding.get("trigger_words") or ()) if isinstance(w, str) and w.strip()]
        final_prompt = _prepend_triggers(prompt, triggers)
        supported_sizes = list(capabilities.supported_sizes) if capabilities is not None else []
        target_ratio = "1:1" if role == "reaction" else (aspect_ratio or profile.default_aspect_ratio)
        width, height = size_for_aspect_ratio(target_ratio, supported_sizes)
        return VisualSlot(
            role=role,
            source_kind="generated",
            variant=resolved_variant,
            prompt=final_prompt,
            adapters=adapters,
            width=width,
            height=height,
        )

    def _resolve_evidence_slot(
        self,
        profile: VisualChannelProfile,
        *,
        comment_card_sha256: str | None,
        screenshot_ref: Mapping[str, Any] | None,
        video_frame_ref: Mapping[str, Any] | None,
    ) -> VisualSlot | None:
        if comment_card_sha256 and profile.supports_comment_card:
            return VisualSlot(
                role="evidence",
                source_kind="comment_card",
                sha256=str(comment_card_sha256),
            )
        if screenshot_ref and (screenshot_ref.get("sha256") or screenshot_ref.get("asset_id")):
            return VisualSlot(
                role="evidence",
                source_kind="screenshot",
                asset_id=str(screenshot_ref.get("asset_id") or "") or None,
                sha256=str(screenshot_ref.get("sha256") or "") or None,
                width=screenshot_ref.get("width"),
                height=screenshot_ref.get("height"),
            )
        if video_frame_ref and (video_frame_ref.get("sha256") or video_frame_ref.get("asset_id")):
            return VisualSlot(
                role="evidence",
                source_kind="video_frame",
                asset_id=str(video_frame_ref.get("asset_id") or "") or None,
                sha256=str(video_frame_ref.get("sha256") or "") or None,
                width=video_frame_ref.get("width"),
                height=video_frame_ref.get("height"),
            )
        return None

    def plan(
        self,
        *,
        channel_id: str,
        character_id: str,
        draft: str,
        context: Any = "",
        account_id: str = "",
        session_key: str = "",
        use_memes: bool = True,
        generate_images: bool = True,
        comment_card_sha256: str | None = None,
        screenshot_ref: Mapping[str, Any] | None = None,
        video_frame_ref: Mapping[str, Any] | None = None,
        gallery_fit: GalleryFit | None = None,
        preferred_role: VisualRole | None = None,
        preferred_gallery_asset_id: str | None = None,
        preferred_variant: Literal["q", "mature"] | None = None,
        preferred_prompt: str = "",
        aspect_ratio: str | None = None,
        excluded_asset_ids: set[str] | frozenset[str] = frozenset(),
        allow_evidence_plus_reaction: bool = True,
        now: float | None = None,
    ) -> VisualPlan:
        """Select a bounded, latency-safe tiered `VisualPlan` for a channel message or draft."""
        profile = self.resolve_profile(channel_id)
        if profile.max_attachments <= 0 or preferred_role == "text_only":
            return VisualPlan(
                channel_id=profile.channel_id,
                slots=[VisualSlot(role="text_only", source_kind="text_only", caption_text=draft[:240])],
                gallery_fit="none",
                reason="explicit_text_only" if preferred_role == "text_only" else "channel_max_attachments_zero",
            )

        capabilities = self.resolve_capabilities()
        character = (
            self.store.character(character_id)
            if self.store is not None and callable(getattr(self.store, "character", None))
            else None
        )

        # Tier 1: Real evidence (comment_card / screenshot / video_frame)
        evidence_slot = (
            None
            if preferred_role in {"reaction", "illustration"}
            else self._resolve_evidence_slot(
                profile,
                comment_card_sha256=comment_card_sha256,
                screenshot_ref=screenshot_ref,
                video_frame_ref=video_frame_ref,
            )
        )

        # Tier 2: Gallery reaction candidates filtered by channel constraints & rate cap
        rate_allowed, _ = check_meme_rate_cap(
            self.store,
            profile,
            character_id=character_id,
            account_id=account_id,
            now=now,
        )
        eligible_gallery: list[dict[str, Any]] = []
        if use_memes and rate_allowed and self.catalog is not None:
            raw_items = self.catalog.list(character_id)
            eligible_gallery = filter_gallery_candidates(
                raw_items,
                profile,
                excluded_asset_ids=excluded_asset_ids,
            )

        ranked_gallery: list[dict[str, Any]] = []
        computed_fit: GalleryFit = "none"
        if eligible_gallery:
            ranked_gallery, computed_fit = score_gallery_candidates(
                eligible_gallery,
                draft,
                context,
                character=character,
                store=self.store,
                channel=profile.channel_id,
                session_key=session_key,
                account_id=account_id,
                character_id=character_id,
                now=now,
            )

        selected_gallery: dict[str, Any] | None = None
        if preferred_gallery_asset_id and eligible_gallery:
            selected_gallery = next(
                (item for item in eligible_gallery if item["asset_id"] == preferred_gallery_asset_id),
                None,
            )
            if selected_gallery is not None and gallery_fit is None:
                computed_fit = "strong"
        if selected_gallery is None and ranked_gallery:
            selected_gallery = ranked_gallery[0]

        effective_fit: GalleryFit = gallery_fit or computed_fit
        if selected_gallery is None:
            effective_fit = "none"

        def _gallery_slot(asset: Mapping[str, Any]) -> VisualSlot:
            return VisualSlot(
                role="reaction",
                source_kind="gallery",
                asset_id=str(asset["asset_id"]),
                sha256=str(asset.get("sha256") or "") or None,
                caption_text=str(asset.get("caption_text") or ""),
                width=asset.get("width"),
                height=asset.get("height"),
            )

        # Tier 1 (+ optional Tier 2 gallery reaction 1+1)
        if evidence_slot is not None:
            can_pair = (
                allow_evidence_plus_reaction
                and profile.supports_evidence_plus_reaction
                and profile.max_attachments >= 2
                and selected_gallery is not None
                and effective_fit in {"strong", "moderate"}
            )
            if can_pair and selected_gallery is not None:
                return VisualPlan(
                    channel_id=profile.channel_id,
                    slots=[evidence_slot, _gallery_slot(selected_gallery)],
                    gallery_fit=effective_fit,
                    reason="evidence_plus_gallery_reaction",
                )
            return VisualPlan(
                channel_id=profile.channel_id,
                slots=[evidence_slot],
                gallery_fit=effective_fit,
                reason="evidence_only",
            )

        # Tier 2: Gallery reaction when fit is strong or moderate (unless caller explicitly demands scene illustration)
        if preferred_role != "illustration" and selected_gallery is not None and effective_fit in {"strong", "moderate"}:
            return VisualPlan(
                channel_id=profile.channel_id,
                slots=[_gallery_slot(selected_gallery)],
                gallery_fit=effective_fit,
                reason="gallery_reaction_fit",
            )

        # Tier 2 fallback (generated reaction) or Tier 3 (generated illustration), subject to latency budget
        can_generate = bool(generate_images and profile.supports_generated_illustration)
        wants_illustration = preferred_role == "illustration" or (
            preferred_role is None and profile.channel_id in {"daily_digest", "code_video"}
        )
        gen_role: Literal["reaction", "illustration"] = "illustration" if wants_illustration else "reaction"
        gen_prompt = str(preferred_prompt or draft or "").strip()[:3400]

        if can_generate and gen_prompt and (
            wants_illustration or (effective_fit in {"weak", "none"} and (preferred_role == "reaction" or bool(preferred_prompt)))
        ):
            if profile.latency_budget == "instant_only":
                if selected_gallery is not None and effective_fit == "weak":
                    return VisualPlan(
                        channel_id=profile.channel_id,
                        slots=[_gallery_slot(selected_gallery)],
                        gallery_fit=effective_fit,
                        reason="instant_only_gallery_fallback",
                    )
                return VisualPlan(
                    channel_id=profile.channel_id,
                    slots=[VisualSlot(role="text_only", source_kind="text_only", caption_text=draft[:240])],
                    gallery_fit=effective_fit,
                    reason="instant_only_blocks_generation",
                )

            if profile.latency_budget == "fast_preferred":
                if not profile.deferred_generation_allowed:
                    if selected_gallery is not None and effective_fit == "weak":
                        return VisualPlan(
                            channel_id=profile.channel_id,
                            slots=[_gallery_slot(selected_gallery)],
                            gallery_fit=effective_fit,
                            reason="fast_preferred_gallery_fallback",
                        )
                    return VisualPlan(
                        channel_id=profile.channel_id,
                        slots=[VisualSlot(role="text_only", source_kind="text_only", caption_text=draft[:240])],
                        gallery_fit=effective_fit,
                        reason="fast_preferred_blocks_generation",
                    )
                gen_slot = self._build_generated_slot(
                    role=gen_role,
                    character_id=character_id,
                    profile=profile,
                    capabilities=capabilities,
                    preferred_variant=preferred_variant,
                    prompt=gen_prompt,
                    aspect_ratio=aspect_ratio,
                )
                return VisualPlan(
                    channel_id=profile.channel_id,
                    slots=[gen_slot],
                    gallery_fit=effective_fit,
                    deferred=True,
                    reason="deferred_generation_for_fast_channel",
                )

            # async_ok
            gen_slot = self._build_generated_slot(
                role=gen_role,
                character_id=character_id,
                profile=profile,
                capabilities=capabilities,
                preferred_variant=preferred_variant,
                prompt=gen_prompt,
                aspect_ratio=aspect_ratio,
            )
            return VisualPlan(
                channel_id=profile.channel_id,
                slots=[gen_slot],
                gallery_fit=effective_fit,
                deferred=False,
                reason="generated_illustration" if gen_role == "illustration" else "generated_reaction_fallback",
            )

        if selected_gallery is not None and effective_fit == "weak" and preferred_role != "illustration":
            return VisualPlan(
                channel_id=profile.channel_id,
                slots=[_gallery_slot(selected_gallery)],
                gallery_fit=effective_fit,
                reason="weak_gallery_fallback",
            )

        return VisualPlan(
            channel_id=profile.channel_id,
            slots=[VisualSlot(role="text_only", source_kind="text_only", caption_text=draft[:240])],
            gallery_fit=effective_fit,
            reason="text_only_fallback",
        )

    @staticmethod
    def build_generation_request(
        slot: VisualSlot,
        *,
        aspect_ratio: str = "1:1",
        reference_image_base64: str | None = None,
        seed: int | None = None,
        request_id: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> ImageGenerationRequest:
        """Convert a planned generated `VisualSlot` into an `ImageGenerationRequest`."""
        if slot.source_kind != "generated":
            raise ValueError("仅 generated 类型的 VisualSlot 可构建生图请求")
        width = slot.width or 1024
        height = slot.height or 1024
        merged_extra = dict(extra or {})
        if reference_image_base64:
            merged_extra["reference_image_base64"] = reference_image_base64
        return ImageGenerationRequest(
            request_id=request_id,
            prompt=slot.prompt or "character illustration",
            size=f"{width}x{height}",
            aspect_ratio=aspect_ratio,
            adapters=list(slot.adapters),
            seed=seed,
            extra=merged_extra,
        )


__all__ = [
    "VisualDirector",
    "canonical_visual_channel_id",
    "check_meme_rate_cap",
    "filter_gallery_candidates",
    "score_gallery_candidates",
]
