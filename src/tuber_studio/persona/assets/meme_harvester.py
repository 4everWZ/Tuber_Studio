"""Backward-compatible re-export shim for `persona.assets.harvester`."""

from __future__ import annotations

from ...infra.web_client.fetch import public_https_address  # noqa: F401
from .harvester.kernel import (
    DEFAULT_HARVESTER_CONFIG,
    DISCARD_TTL_SECONDS,
    HARVESTER_CONFIG_KEY,
    IMAGE_EXTS,
    INBOX_BLOB_RE,
    SYNC_TICK_SECONDS,
    HarvesterConfigUpdate,
    MemeHarvester,
)
from .harvester.queue import MAX_QUEUE_ROWS, PENDING_BLOB_RE
from .harvester.sources import register_builtin_meme_source_plugins
from .harvester.sources.bilibili_comments import (
    _character_cue_keywords,
    passes_comment_coarse_filter,
)
from .harvester.sources.bilibili_creator import (
    _extract_article_images,
    _extract_dynamic_images,
)
from .harvester.vlm_screener import (
    CV_RE,
    GITHUB_TREE_RE,
    MAX_FEED_JSON_BYTES,
    MAX_REDIRECTS,
    RL_RE,
    VISION_PASS_CONFIDENCE,
    _clean_title,
    _filename_title,
    _github_contents_api_url,
    _normalize_emotions,
    _normalize_labels,
    _sample_frames_bounded,
    parse_public_https_url,
    retag_existing_gallery,
)

__all__ = [
    "CV_RE",
    "DEFAULT_HARVESTER_CONFIG",
    "DISCARD_TTL_SECONDS",
    "GITHUB_TREE_RE",
    "HARVESTER_CONFIG_KEY",
    "HarvesterConfigUpdate",
    "IMAGE_EXTS",
    "INBOX_BLOB_RE",
    "MAX_FEED_JSON_BYTES",
    "MAX_QUEUE_ROWS",
    "MAX_REDIRECTS",
    "MemeHarvester",
    "PENDING_BLOB_RE",
    "RL_RE",
    "SYNC_TICK_SECONDS",
    "VISION_PASS_CONFIDENCE",
    "_character_cue_keywords",
    "_clean_title",
    "_extract_article_images",
    "_extract_dynamic_images",
    "_filename_title",
    "_github_contents_api_url",
    "_normalize_emotions",
    "_normalize_labels",
    "_sample_frames_bounded",
    "parse_public_https_url",
    "passes_comment_coarse_filter",
    "public_https_address",
    "register_builtin_meme_source_plugins",
    "retag_existing_gallery",
]
