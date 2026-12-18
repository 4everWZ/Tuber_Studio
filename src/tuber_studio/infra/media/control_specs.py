"""Cache limits are readable. Eviction and cleanup stay in the workbench."""

from ...core.control_plane import ControlFieldSpec, system_policy_specs
from .cache import CATEGORIES, CachePolicy

CACHE_CONTROL_SPECS = system_policy_specs(CachePolicy, "cache", {
    "video_limit_mib": ("视频缓存容量（MiB）", "T0"),
    "music_limit_mib": ("音乐缓存容量（MiB）", "T0"),
    "speech_limit_mib": ("语音缓存容量（MiB）", "T0"),
    "browsing_limit_mib": ("浏览缓存容量（MiB）", "T0"),
    "temporary_limit_mib": ("临时缓存容量（MiB）", "T0"),
    "assets_limit_mib": ("素材预览缓存容量（MiB）", "T0"),
    "meme_inbox_limit_mib": ("表情收件箱容量（MiB）", "T0"),
    "meme_inbox_max_items": ("表情收件箱条数上限", "T0"),
})

CACHE_CLEANUP_SPEC = ControlFieldSpec(
    domain="system",
    target="system.cache.clear",
    title="清理缓存",
    kind="action",
    value_schema={"type": "string", "enum": [*CATEGORIES, "all"]},
    risk_tier="T2",
    allowed_scopes=["persistent"],
    settings_href="#settings",
)
