import time
from types import SimpleNamespace

from tests.support.operations_helpers import browsing as browsing_fixture  # noqa: F401
from tests.support.operations_helpers import finished
from tuber_studio.core.models import ResponsesConfig
from tuber_studio.infra.inference.responses_provider import ResponseTurn
from tuber_studio.operations.kernel.browsing_turns import (
    _recent_account_context,
    _third_party_skip_reason,
    run_native_browsing_response,
)
from tuber_studio.operations.kernel.l2_bridge import ContextNode, create_context_tree
from tuber_studio.operations.kernel.models import ResponseDecision
from tuber_studio.operations.kernel.session import _call_single_turn, run_tool_session
from tuber_studio.operations.kernel.tools import OperationToolSession

browsing = browsing_fixture


async def test_evidence_store_deduplicates_by_bvid_and_source_version_and_cleans_orphans(browsing):  # noqa: F811
    ev = browsing.evidence
    mat = {
        "metadata": {"bvid": "BV1dedup", "title": "测试视频"},
        "parts": [{"cid": 1, "segments": []}],
        "segments": [],
    }
    first_id, first_mat = await ev._store(dict(mat), expires_at=time.time() + 600)
    second_id, _ = await ev._store(dict(mat), expires_at=time.time() + 1200)
    assert first_id == second_id
    rows = browsing.store.all("SELECT id, source_version FROM browsing_materials WHERE bvid='BV1dedup'")
    assert len(rows) == 1
    assert rows[0]["source_version"] == first_mat["source_version"]

    # Changed metadata/parts computes a different source_version and writes a fresh material identity.
    third_id, _ = await ev._store(
        {
            "metadata": {"bvid": "BV1dedup", "title": "测试视频 v2"},
            "parts": [{"cid": 1, "segments": []}],
            "segments": [],
        },
        expires_at=time.time() + 1200,
    )
    assert third_id != first_id

    # force=True writes a distinct material identity.
    forced_id, _ = await ev._store(dict(mat), expires_at=time.time() + 1200, force=True)
    assert forced_id != first_id

    # Expired unreferenced material + 32-hex orphan json file are unlinked by cleanup_expired.
    orphan = ev.directory / ("deadbeef" * 4 + ".json")
    orphan.write_text("{}", encoding="utf-8")
    expired_id, _ = await ev._store(
        {"metadata": {"bvid": "BV1exp"}, "parts": [{"cid": 2, "segments": []}], "segments": []},
        expires_at=time.time() - 10,
    )
    expired_file = ev.directory / f"{expired_id}.json"
    assert expired_file.exists()
    ev.cleanup_expired()
    assert not orphan.exists()
    assert not expired_file.exists()


async def test_session_enforces_at_least_1024_output_tokens_when_thinking_enabled():
    seen_budgets: list[int] = []

    class FakeClient:
        config = ResponsesConfig(
            base_url="https://api.example.com/v1",
            model="test-27b",
            max_output_tokens=512,
        )

        async def create(self, input, *, tools=(), tool_choice=None, store=False, thinking=True, max_output_tokens=None):
            seen_budgets.append(int(max_output_tokens))
            return ResponseTurn("resp_1", (), "短短一句评论", {"id": "resp_1"})

    rt = SimpleNamespace(operation_responses=FakeClient(), settings=None)
    tree = create_context_tree(
        ContextNode(node_id="root", kind="base", messages=({"role": "system", "content": "sys"},))
    )
    branch = tree.add_node(
        ContextNode(
            node_id="branch-1",
            kind="branch",
            parent_id=tree.root_id,
            messages=({"role": "user", "content": "看下这条"},),
        )
    )
    turn, _ = await _call_single_turn(rt, tree, branch.node_id, [], thinking=True, max_output_tokens=None)
    assert turn.text == "短短一句评论"
    assert seen_budgets[-1] >= 1024

    res = await run_tool_session(
        rt,
        tree,
        branch.node_id,
        OperationToolSession(
            channel="browsing",
            character={"id": "whale", "version": 1, "name": "大肥鱼"},
            account_id="100",
        ),
        tool_names=(),
        max_output_tokens=512,
        thinking=True,
    )
    assert res.action == "speak"
    assert seen_budgets[-1] >= 1024


def test_third_party_skip_reason_guards_up_complaints_structurally():
    character = {"id": "whale", "version": 1, "name": "大肥鱼"}
    bound = {
        "thread": {"addressing": {"conversation_nature": "general_public_comment", "is_explicitly_mentioned": False, "is_reply_to_self": False}},
        "actor_roles": {"video_author": {"is_self": False, "name": "隔壁老王"}},
    }
    ctx = {"source": {"text": "UP主怎么天天催更还不更新，太敷衍了吧"}, "target": {"bvid": "BV1up"}}
    skip = _third_party_skip_reason(ctx, bound, character, True)
    assert skip is not None and skip[0] == "no_interest"

    # Explicit mention of Aqua bypasses structural skip.
    assert _third_party_skip_reason(
        {"source": {"text": "大肥鱼怎么看UP主这操作"}, "target": {}},
        bound,
        character,
        True,
    ) is None

    # Own video bypasses structural third-party UP skip.
    own_bound = {
        "thread": {"addressing": {"conversation_nature": "general_public_comment", "is_explicitly_mentioned": False, "is_reply_to_self": False}},
        "actor_roles": {"video_author": {"is_self": True, "name": "大肥鱼"}},
    }
    assert _third_party_skip_reason(ctx, own_bound, character, True) is None


async def test_native_browsing_holds_avalon_risk_and_cliche_repeats_without_rewriting(browsing):  # noqa: F811
    await browsing.configure({"max_replies_per_video": 0, "recipient_cooldown_seconds": 0})
    await finished(browsing, preview=True)
    main = browsing.intents()[0]
    row = browsing.repo.round(main["round_id"])
    account_id = row["account_id"]
    bvid = "BV1avalonhold"
    for idx in range(2):
        intent = browsing.publication._intent(
            row,
            "reply_public",
            {"type": 1, "oid": "1", "bvid": bvid, "root": str(1 + idx), "parent": str(1 + idx), "recipient": str(200 + idx), "source_text": "你好"},
            ResponseDecision(
                action="reply_public",
                text="先吃一口热白饭再接着看",
                reason="specific_detail",
                evidence_ids=main["evidence"],
            ),
            main["material_keys"],
            main["evidence"],
        )
        browsing.store.execute("UPDATE browsing_intents SET status='published' WHERE id=?", (intent["id"],))

    recent_texts, same_bv = _recent_account_context(browsing.decisions, account_id, bvid)
    assert same_bv == 2
    assert any("热白饭" in t for t in recent_texts)

    # Mock native turn to emit a long (>45 chars), combative draft on same BV.
    flagged_text = "这波简直糊弄人，难道还要在这里继续骂着打架看下去吗，真的太离谱了，越看越气简直停不下来，难道大家都不管管吗？"

    class FakeResponses:
        config = ResponsesConfig(base_url="https://api.example.com/v1", model="test-27b", max_output_tokens=1024)

        async def create(self, *args, **kwargs):
            return ResponseTurn("resp_risk", (), flagged_text, {"id": "resp_risk"})

    browsing.runtime.operation_responses = FakeResponses()
    material = {"metadata": {"bvid": bvid, "title": "风险测试视频", "uploader_name": "某UP"}, "segments": []}
    context = {
        "target": {"bvid": bvid, "oid": "1", "root": "10", "parent": "11"},
        "source": {"comment_id": "11", "author_name": "路人", "author_id": "200", "text": "这段剪辑怎么样"},
        "items": [],
    }
    bound = {
        "thread": {"addressing": {"conversation_nature": "general_public_comment", "is_explicitly_mentioned": False, "is_reply_to_self": False}},
        "actor_roles": {"video_author": {"is_self": False, "name": "某UP", "uid": "999"}},
    }
    decision = await run_native_browsing_response(
        browsing.decisions,
        row,
        material,
        context,
        frozenset({"reply_public", "skip"}),
        "reply_public",
        None,
        data={"prompt": "test"},
        bound=bound,
        recent=[],
        comment_materials=[],
        allow_public=True,
        allow_comment_like=False,
        dynamic_source=None,
        video_actions=False,
        source_links=(),
    )
    assert decision.action == "reply_public"
    # Preserves original model text verbatim without silent rewriting.
    assert decision.text == flagged_text
    # Generation checkpoint is held in awaiting_review so publication forces manual review.
    saved = browsing.store.one("SELECT state FROM operation_continuations WHERE id=?", (decision._generation_id,))
    assert saved is not None and saved["state"] == "awaiting_review"
    avalon = (decision._mention_selection or {}).get("avalon_risk") or {}
    assert avalon.get("flagged") is True
    assert set(avalon.get("reasons") or []) >= {"length_over_45", "combative_word", "same_bv_burst"}
