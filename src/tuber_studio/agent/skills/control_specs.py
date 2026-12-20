"""Video production preferences and explicit workbench-only publication boundaries."""

from ...core.control_plane import ControlFieldSpec, system_policy_specs
from .creation.articles import ArticlePolicy, Revision
from .remotion_publication import StageOrPublishVideoArgs
from .remotion_video import VideoProductionPolicy

VIDEO_CONTROL_SPECS = system_policy_specs(VideoProductionPolicy, "video", {
    "publish_mode": ("视频投稿模式", "T2"),
    "auto_publish_enabled": ("视频自动投稿授权", "T2"),
    "default_fps": ("默认视频帧率", "T0"),
    "default_width": ("默认视频宽度", "T0"),
    "default_height": ("默认视频高度", "T0"),
    "default_include_avatar": ("默认加入角色", "T0"),
    "default_bgm_enabled": ("默认加入背景音乐", "T0"),
    "default_line_pause_seconds": ("默认台词间隔（秒）", "T0"),
    "default_scene_pause_seconds": ("默认场景间隔（秒）", "T0"),
    "default_narration_speed": ("默认讲述配音速度（倍）", "T0"),
    "max_render_concurrency": ("渲染并发上限", "T0"),
    "render_timeout_seconds": ("渲染超时（秒）", "T0"),
    "upload_timeout_seconds": ("上传超时（秒）", "T0"),
}, settings_href="#videos", writable_fields=frozenset({"default_narration_speed"}))

ARTICLE_CONTROL_SPECS = system_policy_specs(ArticlePolicy, "articles", {
    "auto_publish_enabled": ("专栏独立自主投稿授权", "T2"),
}, settings_href="#videos")

ARTICLE_SUBMISSION_SPEC = ControlFieldSpec(
    domain="system", target="system.articles.submit", title="专栏投稿", kind="action",
    value_schema=Revision.model_json_schema(), model_binding=Revision.__name__,
    risk_tier="T2", allowed_scopes=["persistent"], settings_href="#videos",
)

VIDEO_SUBMISSION_SPEC = ControlFieldSpec(
    domain="system",
    target="system.video.submit",
    title="视频投稿",
    kind="action",
    value_schema=StageOrPublishVideoArgs.model_json_schema(),
    model_binding=StageOrPublishVideoArgs.__name__,
    risk_tier="T2",
    allowed_scopes=["persistent"],
    settings_href="#videos",
)
