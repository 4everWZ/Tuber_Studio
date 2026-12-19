"""Home service wiring. The room survives renderer and resource plugin downtime."""

from .service import HomeService


def register_builtin_home(runtime, hub):
    from .resource import HomeResource

    def remember(character, receipt):
        scope = runtime.tasks.identity.binding()[:3]
        if scope[1] == character["id"] and runtime.daily_memory.preference(scope)["enabled"]:
            runtime.unified_memory.add_memory(
                f"我布置了家园，{receipt.summary}。", character_id=character["id"], scope="owner",
                source="home", source_key=f"home:{character['id']}:{receipt.revision}", enforce_limit=True,
            )

    def notify():
        updates = getattr(runtime, "control_updates", None)
        if updates is not None:
            updates.notify(domains=["persona"], scope="persistent", action="updated")

    registry = hub.get_registry("resource")
    runtime.home = HomeService(
        runtime.store, active=lambda: runtime.character, authority=lambda: runtime.tasks.identity(),
        timezone=lambda: runtime.world_state.timezone(), registry=registry, source_id=HomeResource.meta.id,
        remember=remember, notify=notify,
    )
    registry.register(HomeResource(runtime.home))
