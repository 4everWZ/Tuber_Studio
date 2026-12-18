"""Select registered capabilities and contain failures at each plugin boundary."""

from ...core.plugins import PluginMeta
from ...infra.media.replay_codec import ReplayCodec


class LocalMedia(ReplayCodec):
    meta = PluginMeta(
        id="local_av",
        domain="replay_media",
        name="本地音画压缩与切片",
        description="以公共媒体时钟压缩录播，保留现场原声。",
    )
