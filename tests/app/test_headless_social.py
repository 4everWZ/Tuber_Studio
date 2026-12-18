"""Operator memory and skills must be wired before any HTTP or Chat entry point."""

from tuber_studio.app import factory
from tuber_studio.persona.interaction import Interaction
from tuber_studio.persona.memory.daily.repository import DailyMemoryRepository


def test_no_route_registration_needed_for_private_identity(settings, monkeypatch):
    monkeypatch.setattr(factory, "register_all_routes", lambda *args, **kwargs: None)
    app = factory.create_app(settings)
    rt = app.state.runtime
    try:
        assert not hasattr(app.state, "operator_chat")
        assert rt.daily_memory.private_owner == rt.tasks.identity.principal
        assert rt.private_sharing.authority is rt.tasks.identity
        assert rt.relationships._channels is rt.private_sharing.registry
        assert rt.reply_operations is not None
        assert callable(rt.social.command_model)
        assert not rt.store.one("SELECT 1 FROM sqlite_master WHERE name='operator_chat_turns'")
        role = rt.character
        scope = ("first", role["id"], role["version"])

        def projection(account, uid):
            return rt.world_state.social_context(role, account, "demo", uid, channel="comment_reply")

        rt.world_state.affect.record_signal(
            f"first:{role['id']}:demo:peer",
            annoyance_delta=1.0,
        )
        assert projection("first", "peer")["current_emotion"] == "angry"
        assert "current_emotion" not in projection("first", "other")
        assert "current_emotion" not in projection("second", "peer")
        rt.daily_memory.set_preference(scope, False)
        assert "current_emotion" not in projection("first", "peer")
        other = ("second", *scope[1:])
        assert not rt.daily_memory.preference(other)["enabled"]
        detached = DailyMemoryRepository(rt.store)
        assert not detached.preference(other)["enabled"]
        service = Interaction(rt.store)
        turn = dict(account="second", character=role["id"], actor="owner", thread="call")
        assert service.should_listen(channel="voice", text="嗯", **turn)
        assert not service.should_listen(channel="voice", text="明天呢？", **turn)
        rt.daily_memory.set_preference(scope, True)
        assert rt.daily_memory.preference(other)["enabled"]
    finally:
        rt.store.close()
