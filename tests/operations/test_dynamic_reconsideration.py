"""No-network replay of cross-channel posting and deferred public ideas."""

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from tests.support.builders import public_memory
from tests.support.builders import service as service
from tuber_studio.core.errors import SendLimitReached
from tuber_studio.infra.inference.responses_provider import FunctionCall, ResponseTurn
from tuber_studio.operations.kernel.public_expression import reserve_expression
from tuber_studio.persona.interaction import Interaction

ACCOUNT = "injected-test-account"
POINT = "鱼片切厚一点就能吃出虾滑的口感。"


async def configure(service):
    service.account.display_account_id = lambda: ACCOUNT
    await service.set_policy({
        "enabled": True, "auto_publish": True, "min_post_interval_seconds": 0, "max_posts_per_day": 0,
    })


def decide(service, caption="", *, point="", ids=()):
    service.runtime.operation_llm.output = json.dumps({
        "action": "post" if caption else "wait", "reason": "一个想法", "content": caption,
        "source_ids": list(ids), "points": [{"text": point, "source_ids": list(ids)}] if point else [],
        "next_evaluation_seconds": 1800,
    })


def comment(service, caption):
    actor = service._character()
    return service.operations.reserve(
        ACCOUNT, actor, "comment1", "comments", admission_hook=lambda token: reserve_expression(
            service.store, token, account=ACCOUNT, character=actor["id"], resource="BV00TEST1234", text=caption,
        ),
    )


@pytest.mark.parametrize("caption,point", [
    (POINT, ""), (POINT[:-1] + "！", ""), ("把鱼片切厚一点，就能吃出虾滑的口感呀。", POINT),
])
async def test_delivered_comment_blocks_autonomous_dynamic(service, caption, point):
    await configure(service)
    service.operations.finish(comment(service, POINT), "published", receipt={"rpid": "101"})
    decide(service, caption, point=point)
    assert (await service.evaluate())["status"] == "pending_review"
    assert not service.sent
    assert service.store.one("SELECT COUNT(*) AS n FROM public_expression_claims")["n"] == 1


async def test_dynamic_point_reaches_comment_guard_without_hidden_time_limit(service):
    await configure(service)
    ago = time.time() - 51
    service.store.execute(
        "INSERT INTO dynamic_posts(character_id,character_version,account_id,content,sources,source_ids,status,"
        "receipt,published_at,attempted_at,created_at) VALUES(?,?,?,?,?,?,'published',?,?,?,?)",
        (service._character()["id"], 1, ACCOUNT, "月亮爬上了屋檐。", "[]", "[]",
         '{"dynamic_id":"111"}', ago, ago, ago),
    )
    memory = public_memory(service, POINT)
    sid = f"memory:{memory}"
    decide(service, "把鱼片切厚一点，就能吃出虾滑的口感呀。", point=POINT, ids=[sid])
    assert (await service.evaluate())["status"] == "published"
    assert len(service.sent) == 1
    assert json.loads(service.runtime.operation_llm.calls[-1][1]["content"])["role_rhythm"]["delivered_hour"] == 1
    assert service.store.one("SELECT contribution,evidence FROM public_expression_claims") == {
        "contribution": POINT, "evidence": sid,
    }
    with pytest.raises(ValueError, match="其他公开场合"):
        comment(service, POINT)
    # Surface similarity alone is insufficient when the new point differs.
    assert comment(service, "把鱼片切薄一点，反而吃不出虾滑的口感呀。")


def defer(service, caption, *, ids=(), materials=()):
    post = service._save_decision(
        service._character(), False,
        {"action": "post", "reason": "内部任务说明", "content": caption,
         "source_ids": list(ids), "next_evaluation_seconds": 1800},
        list(materials),
    )["post_id"]
    assert service.defer_autonomous(post, SendLimitReached("暂缓", time.time() - 1))
    return post


async def test_only_presented_ideas_consumed_and_overflow_reaches_next_packet(service):
    await configure(service)
    ids = [f"memory:{public_memory(service, f'独立想法{i}')}" for i in range(12)]
    material = {s["id"]: s for s in service._sources()}
    posts = {sid: defer(service, f"独立想法 {sid}", ids=[sid], materials=[material[sid]]) for sid in ids}
    decide(service)
    first = await service.evaluate()
    packet = json.loads(service.runtime.operation_llm.calls[-1][1]["content"])
    seen = {s["id"] for s in packet["public_sources"]}
    assert len(seen) == 8
    assert seen == {idea["source_ids"][0] for idea in packet["deferred_ideas"]}
    for sid, post in posts.items():
        row = service._post(post)
        assert row["status"] == ("reconsidered" if sid in seen else "deferred")
        assert row["reconsidered_by"] == (first["id"] if sid in seen else None)
    assert (await service.evaluate())["status"] == "skipped"
    service.store.execute("UPDATE dynamic_posts SET reconsider_at=0 WHERE status='deferred'")
    second = await service.evaluate()
    for sid in set(ids) - seen:
        assert service._post(posts[sid])["reconsidered_by"] == second["id"]
    assert not service.sent


@pytest.mark.parametrize("native", [True, False])
async def test_standalone_topic_reconsidered_without_reusing_draft_or_withdrawn_material(service, native):
    await configure(service)
    original = "今天学会了一种全新的纸船折法。"
    post = defer(service, original)
    memory = public_memory(service, "已撤回的触发材料")
    sid = f"memory:{memory}"
    material = next(m for m in service._sources() if m["id"] == sid)
    hidden = defer(service, "绝对不应再次看到的草稿", ids=[sid], materials=[material])
    service.mark_memory(memory, False)
    packets = []

    async def respond(inputs, **kwargs):
        packets.append(inputs)
        return ResponseTurn(
            "wait",
            (
                FunctionCall(
                    "ed-wait",
                    "decide_dynamic_editorial",
                    {
                        "decision": "wait",
                        "reason": "还没想好",
                        "source_ids": [],
                        "angle": "",
                        "opening_approach": "",
                        "next_evaluation_seconds": 1800,
                    },
                ),
            ),
            "",
            {},
        )

    if native:
        service.runtime.operation_responses = SimpleNamespace(create=respond)
    else:
        decide(service)
        packets = service.runtime.operation_llm.calls
    result = await service.evaluate()
    assert result["action"] == "wait"
    packet = json.dumps(packets[-1], ensure_ascii=False)
    assert "纸船" in packet and original not in packet and "内部任务说明" not in packet
    assert "已撤回" not in packet and "绝对不应" not in packet
    assert service._post(post)["reconsidered_by"] == result["id"]
    assert service._post(hidden)["status"] == "deferred"
    assert not service.sent


async def test_resume_reconsiders_only_the_original_packet(service):
    await configure(service)
    first = defer(service, "木桶里落了一颗松果。")
    packets = []

    async def respond(inputs, **kwargs):
        packets.append(inputs)
        if len(packets) == 1:
            raise httpx.ConnectError("simulated interruption")
        return ResponseTurn(
            "wait",
            (
                FunctionCall(
                    "ed-wait",
                    "decide_dynamic_editorial",
                    {
                        "decision": "wait",
                        "reason": "等一等",
                        "source_ids": [],
                        "angle": "",
                        "opening_approach": "",
                        "next_evaluation_seconds": 1800,
                    },
                ),
            ),
            "",
            {},
        )

    service.runtime.operation_responses = SimpleNamespace(create=respond)
    original = await service.evaluate()
    assert original["continuation"]["state"] == "checkpoint"
    assert service._post(first)["status"] == "deferred"
    later = defer(service, "山坡上有一只小猫。")
    resumed = await service.resume_continuation(f"generation:{original['id']}", original["continuation"]["id"])
    assert packets[0] == packets[1]
    assert service._post(first)["reconsidered_by"] == resumed["decision"]["id"]
    assert service._post(later)["status"] == "deferred"
    assert not service.sent


@pytest.mark.parametrize("verified", [False, True])
async def test_corrected_reading_needs_current_bound_evidence(service, verified):
    await configure(service)
    actor = service._character()
    old = "重测发现输出电压稳定在1.2伏。"
    new = "重测发现输出电压稳定在12伏。"
    scope = {"account": ACCOUNT, "character": actor["id"], "resource": "BV00TEST1234"}
    turn = Interaction(service.store).decide(
        **scope, channel="comment", thread="root", actor="a", event="test", text="实测结果如何？",
        reply=old, signals={"novelty": True, "contribution": old, "evidence": "P1 00:43"},
    )
    token = service.operations.reserve(
        ACCOUNT, actor, "before", "comments", admission_hook=lambda ticket: reserve_expression(
            service.store, ticket, **scope, text=old, decision=turn.id,
        ),
    )
    service.operations.finish(token, "published", receipt={"rpid": "105"})
    memory = public_memory(service, new if verified else "现场重新测量了电压。")
    decide(service, new, point=new, ids=[f"memory:{memory}"])
    assert (await service.evaluate())["status"] == ("published" if verified else "pending_review")
    assert bool(service.sent) == verified


async def test_pending_comment_keeps_cross_channel_claim_until_definitive_failure(service):
    await configure(service)
    token = comment(service, POINT)
    actor = service._character()

    def reserve():
        return service.operations.reserve(
            ACCOUNT, actor, "dynamic1", "dynamics", admission_hook=lambda ticket: reserve_expression(
                service.store, ticket, account=ACCOUNT, character=actor["id"], resource="dynamic",
                text=POINT[:-1] + "！",
            ),
        )

    with pytest.raises(ValueError, match="正在提交"):
        reserve()
    service.operations.finish(token, "rejected")
    assert reserve()


async def test_complete_due_source_group_stays_together_amid_fresh_discoveries(service):
    await configure(service)
    ids = [f"memory:{public_memory(service, f'旧素材{i}')}" for i in range(5)]
    material = [s for s in service._sources() if s["id"] in ids]
    post = defer(service, "这些事情有共同点", ids=ids, materials=material)
    for i in range(6):
        public_memory(service, f"新发现{i}")
    decide(service)
    result = await service.evaluate()
    packet = json.loads(service.runtime.operation_llm.calls[-1][1]["content"])
    assert set(ids) < {s["id"] for s in packet["public_sources"]}
    assert service._post(post)["reconsidered_by"] == result["id"]
