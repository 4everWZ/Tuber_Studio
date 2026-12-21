"""Zero-I/O on-demand live room status snapshot builder (<1ms)."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ...core.live_plugins import RoomStatusSection

VALID_STATUS_SECTIONS: frozenset[str] = frozenset(
    {"all", "time", "plugins", "schedule", "music", "gifts", "account"}
)


_CN_DIGITS = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九")


def _cn_int(value: int) -> str:
    """Convert 0..59 to natural spoken Chinese numerals for TTS compatibility."""
    if value < 10:
        return _CN_DIGITS[value]
    tens, ones = divmod(value, 10)
    if tens == 1:
        return "十" if ones == 0 else f"十{_CN_DIGITS[ones]}"
    return f"{_CN_DIGITS[tens]}十" + ("" if ones == 0 else _CN_DIGITS[ones])


def _spoken_clock(now_dt: datetime) -> str:
    """Format local wall clock in pure spoken Chinese without digits or colons."""
    h = now_dt.hour
    m = now_dt.minute
    if h < 5:
        period, h12 = "凌晨", h
    elif h < 12:
        period, h12 = "上午", h
    elif h == 12:
        period, h12 = "中午", 12
    elif h < 18:
        period, h12 = "下午", h - 12
    else:
        period, h12 = "晚上", h - 12
    h_word = "零" if h12 == 0 else ("两点" if h12 == 2 else f"{_cn_int(h12)}点")
    if not h_word.endswith("点"):
        h_word += "点"
    if m == 0:
        return f"{period}{h_word}整"
    if m < 10:
        return f"{period}{h_word}零{_CN_DIGITS[m]}分"
    return f"{period}{h_word}{_cn_int(m)}分"


def _time_section(host: Any) -> dict[str, Any]:
    tz_name = str(host.timezone() or "Asia/Taipei")
    now_dt = datetime.now(ZoneInfo(tz_name))
    weekdays = ["一", "二", "三", "四", "五", "六", "日"]
    return {
        "timezone": tz_name,
        "local_datetime": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "local_clock_spoken": _spoken_clock(now_dt),
        "weekday": f"星期{weekdays[now_dt.weekday()]}",
        "state": getattr(host, "state", "stopped"),
        "muted": bool(getattr(host, "muted", False)),
        "session_id": getattr(host, "session_id", None),
        "queue_length": len(getattr(host, "queue", ()) or ()),
    }


def _plugins_section(host: Any, registry: Any) -> dict[str, Any]:
    if registry is None:
        return {
            "enabled_plugins": [],
            "enabled_plugin_names": [],
            "active_slot_plugins": {},
            "active_statuses": {},
        }
    cfg = registry.config()
    active_statuses: dict[str, Any] = {}
    enabled_names: list[str] = []
    for pid in cfg.enabled_plugins:
        plugin = registry.get(pid)
        if plugin is None:
            continue
        enabled_names.append(str(plugin.manifest.name or pid))
        try:
            is_active = bool(plugin.is_active(host))
        except Exception:
            is_active = False
        if is_active or pid in cfg.active_slot_plugins.values():
            try:
                active_statuses[pid] = dict(plugin.status(host) or {})
            except Exception:
                active_statuses[pid] = {"active": is_active}
    return {
        "enabled_plugins": list(cfg.enabled_plugins),
        "enabled_plugin_names": enabled_names,
        "active_slot_plugins": dict(cfg.active_slot_plugins),
        "rotation_enabled": bool(cfg.rotation_enabled),
        "rotation_pool": list(cfg.rotation_pool),
        "rotation_trigger": cfg.rotation_trigger,
        "active_statuses": active_statuses,
    }


def _schedule_section(host: Any) -> dict[str, Any]:
    schedules = getattr(host, "live_schedules", None)
    active_schedule = None
    if schedules is not None:
        try:
            raw = schedules.active()
            if isinstance(raw, dict):
                active_schedule = {
                    "id": raw.get("id"),
                    "label": raw.get("label"),
                    "kind": raw.get("kind"),
                    "end_local_display": raw.get("end_local_display"),
                    "remaining_seconds": raw.get("remaining_seconds"),
                }
        except Exception:
            active_schedule = None
    ot = getattr(host, "overtime_theater", None)
    overtime = ot.status() if ot is not None and hasattr(ot, "status") else {"active": False}
    wind_down = (
        host.wind_down_status()
        if hasattr(host, "wind_down_status")
        else {"active": getattr(host, "state", None) == "winding_down"}
    )
    return {
        "active_schedule": active_schedule,
        "overtime": {
            "active": bool(overtime.get("active")),
            "stage": overtime.get("stage"),
            "overtime_minutes": overtime.get("overtime_minutes", 0),
            "remaining_seconds": overtime.get("remaining_seconds", 0),
            "energy_percent": overtime.get("energy_percent", 0.0),
        },
        "winding_down": wind_down,
    }


def _music_section(host: Any) -> dict[str, Any]:
    online_songs = getattr(host, "online_songs", None)
    media = getattr(host, "media", None)
    playback = getattr(host, "playback", None)
    now_playing = None
    if isinstance(playback, dict) and playback.get("song"):
        song = playback["song"].get("song") if isinstance(playback["song"], dict) else None
        if isinstance(song, dict):
            now_playing = {"title": song.get("title"), "artist": song.get("artist")}
    music_cfg = media.config() if media is not None and hasattr(media, "config") else {}
    online_cfg = online_songs.config() if online_songs is not None and hasattr(online_songs, "config") else {}
    return {
        "enabled": bool(online_cfg.get("enabled", False)),
        "default_mode": music_cfg.get("default_mode", "direct"),
        "now_playing": now_playing,
        "queue_length": len(getattr(host, "queue", ()) or ()),
    }


def _gifts_section(host: Any, gift_catalog: Any, registry: Any) -> dict[str, Any]:
    recent = list(getattr(host, "recent_gifts", ()) or ())[-8:]
    rules_summary: list[dict[str, Any]] = []
    unmatched = ""
    if gift_catalog is not None:
        try:
            cfg = gift_catalog.catalog()
            unmatched = cfg.unmatched_default_meaning
            for _, rule in gift_catalog.effective_rules(registry)[:10]:
                rules_summary.append(
                    {
                        "id": rule.id,
                        "gift_names": list(rule.gift_names),
                        "min_coin": rule.min_coin,
                        "meaning": rule.meaning,
                        "effect_kind": rule.effect_kind,
                        "target_plugin_id": rule.target_plugin_id,
                    }
                )
        except Exception:
            pass
    payload: dict[str, Any] = {
        "recent_gifts": [
            {
                "display_name": item.get("display_name"),
                "gift_name": item.get("gift_name"),
                "coins": item.get("coins"),
                "count": item.get("count"),
                "meaning": item.get("meaning"),
            }
            for item in recent
        ],
        "unmatched_default_meaning": unmatched,
        "active_rules": rules_summary,
    }
    presence = getattr(host, "presence", None)
    if presence is not None and hasattr(presence, "gift_leaderboard"):
        payload["session_leaderboard"] = presence.gift_leaderboard(limit=10)
    return payload


def _account_section(host: Any) -> dict[str, Any]:
    """Read cached Bilibili account stats synchronously without network I/O."""
    svc = getattr(host, "account_stats", None)
    if svc is None:
        runtime = getattr(host, "runtime", None)
        svc = getattr(runtime, "account_stats", None) if runtime is not None else None
    if svc is not None and hasattr(svc, "cached"):
        snap = svc.cached()
        return {
            "available": bool(snap.get("available")),
            "account_id": snap.get("account_id"),
            "follower": snap.get("follower"),
            "following": snap.get("following"),
            "archive_views": snap.get("archive_views"),
            "total_likes": snap.get("total_likes"),
            "unread": snap.get("unread") or {},
            "deltas": snap.get("deltas") or {},
            "captured_at": snap.get("captured_at"),
            "stale": bool(snap.get("stale")),
            "stale_reason": snap.get("stale_reason"),
        }
    return {
        "available": False,
        "account_id": None,
        "follower": None,
        "following": None,
        "archive_views": None,
        "total_likes": None,
        "unread": {},
        "deltas": {},
        "captured_at": None,
        "stale": True,
        "stale_reason": "unavailable",
    }


def build_live_room_status(
    host: Any,
    section: RoomStatusSection = "all",
    *,
    registry: Any = None,
    gift_catalog: Any = None,
) -> dict[str, Any]:
    """Build a compact zero-I/O live room status snapshot for the requested section."""
    if section not in VALID_STATUS_SECTIONS:
        raise ValueError(f"未知直播间状态分片: {section}")

    reg = registry if registry is not None else getattr(host, "plugin_registry", None)
    cat = gift_catalog if gift_catalog is not None else getattr(host, "gift_catalog", None)
    ts = round(time.time(), 3)

    if section == "time":
        return {"section": "time", "ts": ts, "time": _time_section(host)}
    if section == "plugins":
        return {"section": "plugins", "ts": ts, "plugins": _plugins_section(host, reg)}
    if section == "schedule":
        return {"section": "schedule", "ts": ts, "schedule": _schedule_section(host)}
    if section == "music":
        return {"section": "music", "ts": ts, "music": _music_section(host)}
    if section == "gifts":
        return {"section": "gifts", "ts": ts, "gifts": _gifts_section(host, cat, reg)}
    if section == "account":
        return {"section": "account", "ts": ts, "account": _account_section(host)}

    return {
        "section": "all",
        "ts": ts,
        "time": _time_section(host),
        "plugins": _plugins_section(host, reg),
        "schedule": _schedule_section(host),
        "music": _music_section(host),
        "gifts": _gifts_section(host, cat, reg),
        "account": _account_section(host),
    }
