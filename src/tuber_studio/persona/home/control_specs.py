"""Owner-approved home placement. No sharing grants in the creative editor."""

from ...core.control_plane import ControlFieldSpec

HOME_EDIT = ControlFieldSpec(
    domain="persona", target="home.edit", title="固定家园物品",
    description="按号主确认的方案固定单件物品或撤销最近布置。限时固定到期后恢复自由布置。",
    allowed_scopes=["persistent", "session"], kind="action", risk_tier="T1",
    settings_href="#personalization#home", value_schema={"type": "string"}, model_binding="ResourceProposal.id",
)
