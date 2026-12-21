"""Fine-grained live show/director settings persistence and override merging helpers."""

from __future__ import annotations

from typing import Any

from ...core.control_plane import merge_effective_dict
from .cold_director import ColdRoomDirector
from .overtime_theater import OvertimeTheater
from .rundown_models import DrawAndGuessFineSettings, TurtleSoupFineSettings


def load_fine_settings(session: Any) -> None:
    raw = session.store.get("live_fine_settings")
    if not isinstance(raw, dict):
        return
    if isinstance(raw.get("cold_director"), dict):
        try:
            session.cold_director.configure(raw["cold_director"])
        except ValueError:
            pass
    if isinstance(raw.get("overtime"), dict):
        try:
            session.overtime_theater.configure(raw["overtime"])
        except ValueError:
            pass
    if isinstance(raw.get("draw_and_guess"), dict):
        try:
            session._draw_guess_fine = DrawAndGuessFineSettings.model_validate(
                session._draw_guess_fine | raw["draw_and_guess"]
            ).model_dump()
        except Exception:
            pass
    if isinstance(raw.get("turtle_soup"), dict):
        try:
            session._turtle_soup_fine = TurtleSoupFineSettings.model_validate(
                session._turtle_soup_fine | raw["turtle_soup"]
            ).model_dump()
        except Exception:
            pass


def base_fine_settings(session: Any) -> dict[str, Any]:
    return {
        "cold_director": session.cold_director.config(),
        "overtime": session.overtime_theater.config(),
        "draw_and_guess": dict(session._draw_guess_fine),
        "turtle_soup": dict(session._turtle_soup_fine),
    }


def effective_fine_settings(session: Any) -> dict[str, Any]:
    base = base_fine_settings(session)
    fine_ov = session.overrides.effective_dict().get("fine_settings")
    if not isinstance(fine_ov, dict) or not fine_ov:
        return base
    merged = merge_effective_dict(base, fine_ov)
    try:
        merged["draw_and_guess"] = DrawAndGuessFineSettings.model_validate(
            merged["draw_and_guess"]
        ).model_dump()
        merged["turtle_soup"] = TurtleSoupFineSettings.model_validate(
            merged["turtle_soup"]
        ).model_dump()
        return merged
    except Exception:
        return base


def validate_fine_settings_patch(session: Any, patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("fine-settings 载荷须为对象")
    merged = merge_effective_dict(effective_fine_settings(session), patch)
    if "cold_director" in patch and patch["cold_director"] is not None:
        ColdRoomDirector().configure(merged["cold_director"])
    if "overtime" in patch and patch["overtime"] is not None:
        OvertimeTheater().configure(merged["overtime"])
    if "draw_and_guess" in patch and patch["draw_and_guess"] is not None:
        DrawAndGuessFineSettings.model_validate(merged["draw_and_guess"])
    if "turtle_soup" in patch and patch["turtle_soup"] is not None:
        TurtleSoupFineSettings.model_validate(merged["turtle_soup"])
    return merged


def save_fine_settings(session: Any, patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("fine-settings 载荷须为对象")
    if "cold_director" in patch and patch["cold_director"] is not None:
        session.cold_director.configure(patch["cold_director"])
    if "overtime" in patch and patch["overtime"] is not None:
        session.overtime_theater.configure(patch["overtime"])
    if "draw_and_guess" in patch and patch["draw_and_guess"] is not None:
        if not isinstance(patch["draw_and_guess"], dict):
            raise ValueError("draw_and_guess 配置必须为字典")
        session._draw_guess_fine = DrawAndGuessFineSettings.model_validate(
            session._draw_guess_fine | patch["draw_and_guess"]
        ).model_dump()
    if "turtle_soup" in patch and patch["turtle_soup"] is not None:
        if not isinstance(patch["turtle_soup"], dict):
            raise ValueError("turtle_soup 配置必须为字典")
        session._turtle_soup_fine = TurtleSoupFineSettings.model_validate(
            session._turtle_soup_fine | patch["turtle_soup"]
        ).model_dump()
    result = base_fine_settings(session)
    session.store.set("live_fine_settings", result)
    return effective_fine_settings(session)
