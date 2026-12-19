"""L0 contracts and protocols for meme source plugins and normalized candidates."""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field, model_validator

from .models import StrictModel
from .plugins import PluginMeta

TagMode = Literal["vlm_overwrite", "vlm_enrich", "trust_manifest"]
MemeStyle = Literal["chibi_reaction", "text_macro", "gif_motion", "scene_art"]


class MemePrivateScope(StrictModel):
    """Verified conversation identity supplied by a private source adapter."""

    channel: str = Field(min_length=1, max_length=48)
    account_id: str = Field(min_length=1, max_length=120)
    character_id: str = Field(min_length=1, max_length=50)
    session_key: str = Field(min_length=1, max_length=240)


class MemeCandidate(StrictModel):
    """Normalized meme candidate emitted by a pull or push meme source plugin."""

    source_plugin_id: str = Field(pattern=r"^[a-z0-9_]{1,48}$")
    source_url: str = ""
    external_ref: str = ""
    title: str = ""
    raw_tags: list[str] = Field(default_factory=list)
    description: str = ""
    author: str = ""
    author_id: str = ""
    license_name: str = ""
    license_url: str = ""
    private: MemePrivateScope | None = None
    usage_scope: Literal["all_channels", "interaction_only"] = "all_channels"
    tag_mode: TagMode = "vlm_overwrite"
    style: MemeStyle | None = None
    extra: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def require_source_locator(self) -> MemeCandidate:
        if not self.source_url.strip() and not self.external_ref.strip():
            raise ValueError("MemeCandidate requires source_url or external_ref")
        return self


class MemePullResult(StrictModel):
    """Paged result returned by a pull-mode MemeSourcePlugin."""

    items: list[MemeCandidate] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False


@runtime_checkable
class MemeSourcePlugin(Protocol):
    """Protocol implemented by pull and push meme harvester source plugins."""

    meta: PluginMeta
    mode: Literal["pull", "push"]

    async def pull(self, source_cfg: dict[str, Any], *, cursor: str | None = None) -> MemePullResult: ...
    def normalize_push(self, payload: dict[str, Any]) -> list[MemeCandidate]: ...


@runtime_checkable
class MemeImageReader(Protocol):
    """Optional source-specific transport for restricted image endpoints."""

    async def read_image(self, url: str, *, browsing: Any, fetch_bytes: Any) -> bytes: ...
