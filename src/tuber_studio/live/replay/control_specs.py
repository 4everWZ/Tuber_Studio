from ...core.control_plane import ControlFieldSpec, system_policy_specs
from ...infra.media.creative_space import SpaceCleanup
from .models import Protection, ReplayPolicy

REPLAY_CONTROL_SPECS = system_policy_specs(
    ReplayPolicy,
    "replay",
    {
        "enabled": ("启用录播", "T1"),
        "retention_days": ("完整录播保留天数", "T1"),
        "quota_gib": ("创作空间上限（GiB）", "T1"),
    },
    settings_href="#videos/replay",
)

REPLAY_OWNER_ACTIONS = tuple(
    ControlFieldSpec(
        domain="system",
        target=f"system.replay.{action}",
        title=label,
        kind="action",
        value_schema=model.model_json_schema(),
        risk_tier="T2",
        allowed_scopes=["persistent"],
        settings_href="#videos/replay/space",
    )
    for action, label, model in (
        ("cleanup", "清理指定创作资产", SpaceCleanup),
        ("protect", "更改创作资产保护", Protection),
    )
)
