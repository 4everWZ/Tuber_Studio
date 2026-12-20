"""No external inference or platform writes. Check session scope in all three readers."""

from uuid import uuid4

import httpx

from tests.support.fake_bilibili import ControlledPlatform
from tuber_studio.app import create_app
from tuber_studio.core.store import dump


async def test_session_switch_guards_transcript_cursor_and_exact_source(settings):
    app = create_app(settings, adapter=ControlledPlatform())
    runtime = app.state.runtime
    chat = app.state.operator_chat
    ctx = chat.context
    store, char = runtime.store, runtime.character
    key = f"operator_conversation:{ctx.private_owner}:{char['id']}"
    path = "/api/v1/agent/chat"
    messages = []
    for index, conversation in enumerate(("a", "b", "a")):
        source = str(uuid4())
        messages.append(source)
        store.execute("INSERT INTO operator_chat_turns VALUES(?,?,?,?,?,?)", (
            source, char["id"], char["version"], f"原话{index}" + "甲" * 2200,
            dump({"private": True, "assistant_context": True, "private_owner": ctx.private_owner,
                  "account_id": ctx.account(), "owner_source": ctx.private_owner, "reply_text": "记录好了",
                  "conversation_id": conversation}), index + 1,
        ))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
        store.set(key, "a")
        scope = ctx.scope(char)
        assert [t["request_id"] for t in chat.history(20, None)["turns"]] == messages[::2]
        assert len(ctx.assistant_history(char, ctx.account(), full_turns=True)) == 4
        api = path + "/source/" + messages[0]
        page = (await client.get(api)).raise_for_status().json()
        assert "原话0" in page["text"] and page["next"] == "turn:" + messages[2]
        cursor = {"offset": page["next_offset"], "revision": page["revision"]}
        assert (await client.get(api, params=cursor)).raise_for_status().json()["available"]
        store.set(key, "b")
        assert scope != ctx.scope(char)
        assert [t["request_id"] for t in chat.history(20, None)["turns"]] == messages[1:2]
        assert (await client.get(path, params={"before": messages[0]})).status_code == 409
        assert not (await client.get(api, params=cursor)).raise_for_status().json()["available"]
        history = ctx.assistant_history(char, ctx.account(), full_turns=True)
        assert len(history) == 2 and "原话1" in history[0]["content"]
        assert {item["conversation_id"] for item in chat.sessions()["sessions"]} == {"a", "b"}
    await app.state.bilibili_account.adapter.close()
    store.close()
