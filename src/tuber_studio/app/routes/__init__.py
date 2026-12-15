"""L4 FastAPI route registration modules grouped by domain boundary."""

from .agent import register_agent_routes
from .agent_tasks import register_task_routes
from .control import register_control_routes
from .entries import register_entry_routes
from .live import register_live_routes
from .observations import register_observation_routes
from .operations import register_browsing_routes, register_operations_routes
from .operations_channels import register_operations_channel_routes
from .persona import register_persona_routes
from .plugins import register_plugin_routes
from .system import register_system_routes
from .video_production import register_video_production_routes

__all__ = [
    "register_agent_routes",
    "register_browsing_routes",
    "register_control_routes",
    "register_entry_routes",
    "register_live_routes",
    "register_observation_routes",
    "register_operations_channel_routes",
    "register_operations_routes",
    "register_persona_routes",
    "register_plugin_routes",
    "register_system_routes",
    "register_task_routes",
    "register_video_production_routes",
]
