"""The day ledger, chat lookup, public source and persona use the same scoped receipts."""
from pathlib import Path

from tests.support.builders import browsing as browsing
from tuber_studio.agent.chat.lookup import workshop_lookup as workshop
from tuber_studio.core.store import dump
from tuber_studio.operations.pulse import latest_completed_video
from tuber_studio.persona.memory.episodic_sources import iter_verified_episodic_records

BV = "BV1ab411c7mD"


def _progress(store, bvid, state, coverage, *, account="a", character="c", updated=200):
    meta = {"bvid": bvid, "title": "灯塔", "description": "蓝色灯塔", "owner": "作者", "aid": 1}
    store.execute(
        "INSERT INTO browsing_video_progress(account_id,character_id,bvid,material,decisions,read_state,updated_at,"
        "watch_evidence) VALUES(?,?,?,?,'[]',?,?,?)", (account, character, bvid,
        dump({"coverage": coverage, "metadata": meta}), state, updated,
        dump({"material": {"metadata": meta | {"aid": 2, "title": "过期片段"}}})),
    )


def test_day_counts_do_not_rewrite_a_partial_read_after_next_day_completion(browsing, monkeypatch):
    store = browsing.store
    window = {"start_at": 100, "next_at": 150}
    monkeypatch.setattr(workshop, "period", lambda *args: window)
    store.execute("INSERT INTO browsing_rounds(id,account_id,character_id,character_version,status,preview,config) "
                  "VALUES ('r','a','c',1,'completed',0,'{}')")
    for num, payload in enumerate([{"coverage": "sampled_visual"}, {"coverage": "sampled_audio"},
                                   {"task_kind": "comment_visit", "coverage": "complete"}]):
        task = f"t{num}"
        store.execute("INSERT INTO browsing_tasks(id,round_id,bvid,status,material_key,payload,updated_at) "
                      "VALUES (?,'r',?,'selected','record',?,110)", (task, BV, dump(payload)))
        browsing.repo.quotas.start_watch(task, "a", "c", BV, 0, now=110+num)
    _progress(store, BV, "complete", "all_available_cc")
    _progress(store, BV, "viewed", "sampled_visual", account="other")
    _progress(store, BV, "viewed", "sampled_visual", character="other")
    args = workshop.WorkshopLookup(collection="watch_count", day="yesterday")
    day = workshop.lookup(browsing, ("a", "c"), args)["metrics"]
    assert (day["started"], day["completed"], day["partial"], day["fully_read"], day["current_fully_read"]) == (1, 1, 1, 0, 1)
    assert len(day["records"]) == 2
    assert not workshop.lookup(browsing, ("other", "c"), args)["metrics"]["started"]
    args = workshop.WorkshopLookup(collection="video", day="yesterday", identity=BV)
    assert workshop.lookup(browsing, ("a", "c"), args)["items"][0]["title"] == "灯塔"
    store.execute("UPDATE browsing_tasks SET payload=json_set(payload,'$.watch_version','first')")
    store.execute("UPDATE browsing_video_progress SET material=json_set(material,'$.source_version','next')")
    assert not workshop.lookup(browsing, ("a", "c"), args)["items"]
    store.execute("UPDATE browsing_video_progress SET material=json_set(material,'$.source_version','first')")
    assert workshop.lookup(browsing, ("a", "c"), args)["items"][0]["title"] == "灯塔"
    assert latest_completed_video(browsing.repo, account_id="a", character_id="c", as_of=130) is None
    assert latest_completed_video(browsing.repo, account_id="a", character_id="c", as_of=230)["summary"] == "蓝色灯塔"


def test_readers_do_not_promote_interrupted_or_comment_only_material(browsing):
    store = browsing.store
    _progress(store, BV, "viewed", "sampled_visual")
    _progress(store, "x", "complete", "comments_only", updated=300)
    _progress(store, "y", "reading", "all_available_cc", updated=400)
    _progress(store, "z", "complete", "title_only", updated=500)
    assert store.watch_history.last_read_at("a", "c") == 200
    rows = iter_verified_episodic_records(store, account_id="a", character_id="c", source_kinds=["watched_video"])
    assert [r["resource"] for r in rows] == [BV]
    assert "部分" in rows[0]["content"] and "过期" not in rows[0]["content"]
    assert latest_completed_video(browsing.repo, account_id="a", character_id="c", as_of=600) is None
    assert store.watch_history.states("a", "c", ["x"])["x"]["read_state"] is None


def test_readers_do_not_reinterpret_operations_tables():
    root = Path(__file__).resolve().parents[2] / "src/tuber_studio"
    for name in ("agent/chat/lookup/workshop_lookup", "persona/context/temporal", "persona/memory/activity_state",
                 "persona/memory/episodic_sources", "persona/memory/fictional_life"):
        code = (root / (name + ".py")).read_text(encoding="utf-8")
        assert "browsing_video_progress" not in code and "browsing_watch_starts" not in code, name
