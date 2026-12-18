"""Local civil calendar. A date alone is never an experience or a posting instruction."""

from datetime import datetime

from ...core.observations import CalendarOpportunity, ObservationContext, ObservationItem
from ...core.plugins import PluginHealth, PluginMeta
from ...persona.memory.fictional_life import calendar_opportunities


class BusinessCalendarPlugin:
    meta = PluginMeta(
        id="business_calendar", domain="observation", name="节日与节气",
        description="按业务时区提供有来源的日历机会，供角色选择。", default_enabled=True,
        capabilities=["calendar"], origin="builtin",
    )

    def calendar(self, now: datetime, timezone: str) -> list[CalendarOpportunity]:
        return [CalendarOpportunity(**value, timezone=timezone) for value in calendar_opportunities(now, timezone)]

    async def collect(self, ctx: ObservationContext) -> list[ObservationItem]:
        return []

    def health(self) -> PluginHealth:
        return PluginHealth(plugin_id=self.meta.id, domain=self.meta.domain, enabled=True, status="ready")
