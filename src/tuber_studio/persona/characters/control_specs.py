"""Scoped authorization for applying an already validated character proposal."""

from ...core.control_plane import ControlFieldSpec

CARD_EDIT = ControlFieldSpec(
    domain="persona",
    target="card.edit",
    title="编辑角色卡",
    description="按号主确认的方案修改当前角色卡",
    allowed_scopes=["persistent", "session"],
    kind="action",
    risk_tier="T1",
    settings_href="#characters",
    value_schema={"type": "string"},
    model_binding="ResourceProposal.id",
)
