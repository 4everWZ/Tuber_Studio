"""Local live-session activity. Only the session started by this plugin can be wound down."""

from ...core.activity import ActivityOffer
from ...core.plugins import PluginMeta
from ...core.time import day_window


class LiveActivityPlugin:
    meta = PluginMeta(
        domain="activity",
        id="live",
        name="直播",
        capabilities=["realtime"],
        description="固定场次启动本地直播会话，自主场次要求已连接演出页，每天最多一场。下播收尾期间保留资源。",
    )

    def __init__(self, runtime):
        self.runtime = runtime

    def _key(self, ctx):
        return f"agenda_live:{ctx.account_id}:{ctx.character_id}:{ctx.character_version}"

    def inspect(self, ctx):
        live = self.runtime.live
        enabled = live.live_schedules.live_enabled()
        record = self.runtime.store.get(self._key(ctx), {})
        active = live.state != "stopped"
        owned = bool(active and record and live.session_id == record.get("session"))
        manual = active and (not owned or live.state == "paused" or live.live_schedules.active() is not None)
        allowed = enabled
        day = day_window(ctx.timezone, ctx.now)["day"]
        reason = ""
        if not enabled:
            reason = "直播功能未开启"
        elif manual:
            reason = "人工暂停" if live.state == "paused" else "已有直播会话"
        elif live.state == "winding_down":
            reason = "正在收尾下播"
        elif active:
            allowed = record.get("occurrence") == ctx.occurrence and (ctx.fixed or ctx.now < record["until"])
            if not allowed:
                reason = "场次结束，等待收尾"
        elif ctx.fixed:
            if record.get("occurrence") == ctx.occurrence:
                allowed, reason = False, "本场已经结束"
        elif record.get("auto_day") == day:
            allowed, reason = False, "今天已自主开播"
        elif not live.overlay:
            allowed, reason = False, "自主开播等待演出页连接"
        return ActivityOffer(
            available=enabled,
            active=active,
            demand=allowed,
            manual=manual,
            resources=["attention", "render", "stage"],
            phase=live.state,
            pausable=not manual and live.state != "winding_down",
            checkpoint=str(live.session_id or "") if active else "",
            reason=reason,
        )

    async def advance(self, ctx):
        live = self.runtime.live
        if not ctx.allowed or live.state != "stopped" or not self.inspect(ctx).demand:
            return
        try:
            await live.control("start")
        except BaseException:
            if live.state == "live":
                await live.control("stop")
            raise
        record = self.runtime.store.get(self._key(ctx), {})
        if not ctx.fixed:
            record["auto_day"] = day_window(ctx.timezone, ctx.now)["day"]
        self.runtime.store.set(
            self._key(ctx),
            record
            | {
                "session": live.session_id,
                "occurrence": ctx.occurrence,
                "until": ctx.deadline
                if ctx.fixed
                else ctx.now + live.overtime_theater.default_base_duration_minutes * 60,
            },
        )

    async def pause(self, ctx, reason):
        live = self.runtime.live
        if live.state != "live" or self.inspect(ctx).manual:
            return
        await live.request_wind_down(reason="日程结束", source="schedule")
        if not live.blocking_tasks() and not live.overlay and not live.busy:
            await live._complete_wind_down_immediately()

    async def close(self):
        pass
