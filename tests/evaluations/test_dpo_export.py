"""Unit tests for the Phase 2 read-only desensitized DPO/ORPO preference-pair exporter."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from tools.check_release_privacy import categories as privacy_categories
from tools.training import export_dpo_pairs as exporter
from tools.training.export_dpo_pairs import AVALON_CLICHE_TICS


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_jsonl(path: Path) -> list[dict]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _create_full_test_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE characters(id TEXT PRIMARY KEY, active_version INTEGER NOT NULL);
            CREATE TABLE character_versions(
                character_id TEXT, version INTEGER, config TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY(character_id, version)
            );
            CREATE TABLE comments(
                id INTEGER PRIMARY KEY, platform TEXT, video_id TEXT, comment_id TEXT,
                thread_id TEXT, parent_comment_id TEXT, platform_user_id TEXT,
                display_name TEXT, content TEXT
            );
            CREATE TABLE drafts(
                id INTEGER PRIMARY KEY, comment_id INTEGER NOT NULL, text TEXT NOT NULL,
                status TEXT NOT NULL, character_id TEXT, character_version INTEGER,
                input_summary TEXT, answer_check TEXT, error TEXT, created_at REAL, updated_at REAL
            );
            CREATE TABLE browsing_intents(
                id TEXT PRIMARY KEY, account_id TEXT, character_id TEXT, character_version INTEGER,
                source_key TEXT, kind TEXT, round_id TEXT, status TEXT, text TEXT, reason TEXT,
                target TEXT, evidence TEXT, error TEXT, created_at REAL, updated_at REAL
            );
            CREATE TABLE dm_inbox(
                id INTEGER PRIMARY KEY, platform TEXT, message_id TEXT, platform_user_id TEXT,
                display_name TEXT, content TEXT, sent_at REAL, character_id TEXT, account_id TEXT
            );
            CREATE TABLE dm_drafts(
                id INTEGER PRIMARY KEY, platform TEXT, platform_user_id TEXT, display_name TEXT,
                source_kind TEXT, source_id INTEGER, character_id TEXT, status TEXT,
                text TEXT, reason TEXT, proposed_text TEXT, error TEXT, account_id TEXT,
                created_at REAL, updated_at REAL
            );
            CREATE TABLE dm_operator_replies(
                id INTEGER PRIMARY KEY, platform TEXT, account_id TEXT, platform_user_id TEXT,
                message_id TEXT, content TEXT, sent_at REAL, character_id TEXT
            );
            CREATE TABLE dynamic_decisions(
                id INTEGER PRIMARY KEY, character_id TEXT, reason TEXT, content TEXT, sources TEXT
            );
            CREATE TABLE dynamic_posts(
                id INTEGER PRIMARY KEY, decision_id INTEGER, character_id TEXT, content TEXT,
                reason TEXT, source_ids TEXT, sources TEXT, status TEXT, delivery_key TEXT,
                error TEXT, created_at REAL, updated_at REAL
            );
            CREATE TABLE dynamic_edits(
                request_id TEXT PRIMARY KEY, post_id INTEGER NOT NULL, account_id TEXT,
                character_id TEXT, platform_id TEXT, original TEXT NOT NULL,
                caption TEXT NOT NULL, outgoing TEXT NOT NULL, status TEXT NOT NULL
            );
            """
        )

        whale_card = {
            "id": "whale",
            "name": "Aqua",
            "display_name": "Aqua",
            "aliases": ["大肥鱼", "小鲸鱼"],
            "self_description": "蓝发小鲸鱼少女 Aqua，清爽机灵带点轻度傲娇。",
            "speaking_style": "短句口语、直奔重点。",
            "core": {"blacklist": ["作为一个AI", "白饭已经揭盖", "定制禁词"]},
        }
        other_card = {
            "id": "other",
            "name": "Other",
            "core": {"blacklist": ["模板词"]},
        }
        conn.execute("INSERT INTO characters(id, active_version) VALUES('whale', 1)")
        conn.execute("INSERT INTO characters(id, active_version) VALUES('other', 1)")
        conn.execute(
            "INSERT INTO character_versions(character_id, version, config, created_at) VALUES('whale', 1, ?, 1.0)",
            (json.dumps(whale_card, ensure_ascii=False),),
        )
        conn.execute(
            "INSERT INTO character_versions(character_id, version, config, created_at) VALUES('other', 1, ?, 1.0)",
            (json.dumps(other_card, ensure_ascii=False),),
        )

        # 1. browsing_intents: shared source_key with cliche tic repeated across rows + operator_replied
        conn.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "bi-1",
                "900000000000001",
                "whale",
                1,
                "bv:BV1test001:c1",
                "reply_public",
                "r1",
                "published",
                "那个卡扣最后竟然稳稳扣上了，手速真快。",
                "手工视频回复",
                json.dumps(
                    {
                        "bvid": "BV1test001",
                        "title": "手工卡扣复刻",
                        "author_name": "木工阿明",
                        "source_text": "@木工阿明 这段差点崩飞吓死我了",
                    },
                    ensure_ascii=False,
                ),
                None,
                None,
                10.0,
                10.0,
            ),
        )
        conn.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "bi-old-tic",
                "900000000000001",
                "whale",
                1,
                "bv:BV1other:c9",
                "reply_public",
                "r0",
                "published",
                "今天天气热得像散热风扇在转。",
                "闲聊",
                json.dumps({"bvid": "BV1other", "source_text": "好热呀"}, ensure_ascii=False),
                None,
                None,
                5.0,
                5.0,
            ),
        )
        conn.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "bi-2",
                "900000000000001",
                "whale",
                1,
                "bv:BV1test001:c1",
                "reply_public",
                "r1",
                "rejected",
                "我散热风扇都要转冒烟了，定制禁词也压不住。",
                "手工视频回复",
                json.dumps({"bvid": "BV1test001", "source_text": "这段差点崩飞吓死我了"}, ensure_ascii=False),
                None,
                "重复口癖",
                11.0,
                11.0,
            ),
        )
        conn.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "bi-op",
                "900000000000001",
                "whale",
                1,
                "bv:BV1test002:c2",
                "reply_public",
                "r2",
                "operator_replied",
                "作为一个AI，我理解你的心情。",
                "评论区回应",
                json.dumps(
                    {
                        "bvid": "BV1test002",
                        "source_text": "新涂装配色挺好看",
                        "account_reply": {"text": "蓝白涂装确实耐看，细节给得很足。"},
                    },
                    ensure_ascii=False,
                ),
                None,
                None,
                12.0,
                12.0,
            ),
        )
        # Non-whale row to verify --character-id filtering
        conn.execute(
            "INSERT INTO browsing_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "bi-other-char",
                "900000000000002",
                "other",
                1,
                "bv:BV1otherchar:c1",
                "reply_public",
                "r3",
                "operator_replied",
                "模板词别再用啦",
                "other",
                json.dumps(
                    {
                        "bvid": "BV1otherchar",
                        "source_text": "你好",
                        "account_reply": {"text": "你好呀，欢迎常来。"},
                    },
                    ensure_ascii=False,
                ),
                None,
                None,
                13.0,
                13.0,
            ),
        )

        # 2. drafts + comments: operator_replied + shared topic pair
        conn.execute(
            "INSERT INTO comments VALUES(1, 'bilibili', 'BV1draft01', '1001', '1001', '', '900000000000011', '路人甲', '这期剪辑节奏好丝滑')"
        )
        conn.execute(
            "INSERT INTO drafts VALUES(1, 1, '白饭已经揭盖，谢谢夸奖！', 'operator_replied', 'whale', 1, '', ?, NULL, 20.0, 20.0)",
            (json.dumps({"account_reply": {"text": "转场那几刀切得确实利落，看着特爽。"}}, ensure_ascii=False),),
        )

        # 3. dm_drafts: proposed_text revision + dm_operator_replies vs rejected
        conn.execute(
            "INSERT INTO dm_inbox VALUES(1, 'bilibili', 'msg-1', '900000000000021', '私信小陈', '今天直播几点开呀？', 30.0, 'whale', '900000000000001')"
        )
        conn.execute(
            "INSERT INTO dm_drafts VALUES(1, 'bilibili', '900000000000021', '私信小陈', 'dm', 1, 'whale', 'published', '晚上八点准时开播，到时候见。', '回答开播时间', '作为一个AI，我无法确认具体排期。', NULL, '900000000000001', 31.0, 32.0)"
        )
        conn.execute(
            "INSERT INTO dm_inbox VALUES(2, 'bilibili', 'msg-2', '900000000000022', '私信小李', '新歌听起来有点累了', 33.0, 'whale', '900000000000001')"
        )
        conn.execute(
            "INSERT INTO dm_drafts VALUES(2, 'bilibili', '900000000000022', '私信小李', 'dm', 2, 'whale', 'rejected', '定制禁词，先别硬撑了。', '安慰粉丝', '', NULL, '900000000000001', 34.0, 34.0)"
        )
        conn.execute(
            "INSERT INTO dm_operator_replies VALUES(1, 'bilibili', '900000000000001', '900000000000022', 'op-2', '听着就累了，早点休息喝口水吧。', 35.0, 'whale')"
        )

        # 4. dynamic_posts + dynamic_decisions + dynamic_edits
        conn.execute(
            "INSERT INTO dynamic_decisions VALUES(1, 'whale', '分享新视频观后感', '作为AI总结一下今天的视频。', ?)",
            (json.dumps([{"title": "木工机械科普", "bvid": "BV1dyn01"}], ensure_ascii=False),),
        )
        conn.execute(
            "INSERT INTO dynamic_posts VALUES(1, 1, 'whale', '刚刷完这期木工机械科普，那个卡榫结构挺巧妙的。', '分享新视频观后感', '[\"BV1dyn01\"]', '[]', 'published', 'del-1', NULL, 40.0, 41.0)"
        )
        conn.execute(
            "INSERT INTO dynamic_posts VALUES(2, 1, 'whale', '白饭已经揭盖，这个视频值得一看！', '分享新视频观后感', '[\"BV1dyn01\"]', '[]', 'rejected', 'del-1', '触发黑名单词', 39.0, 39.0)"
        )
        conn.execute(
            "INSERT INTO dynamic_edits VALUES('edit-1', 1, '900000000000001', 'whale', 'dyn-1', '刚刷完这期，作为一个AI觉得还行。', '刚刷完这期木工机械科普，卡榫设计绝了。', '刚刷完这期木工机械科普，卡榫设计绝了。', 'published')"
        )

        conn.commit()
    finally:
        conn.close()


def test_strictly_readonly_sqlite_access_on_readonly_file(tmp_path: Path) -> None:
    db_path = tmp_path / "studio.db"
    out_path = tmp_path / "out.jsonl"
    _create_full_test_db(db_path)

    before_hash = _sha256(db_path)
    before_mtime = db_path.stat().st_mtime_ns
    os.chmod(db_path, stat.S_IREAD)
    try:
        rc = exporter.main(["--db", str(db_path), "--out", str(out_path), "--character-id", "whale"])
    finally:
        os.chmod(db_path, stat.S_IREAD | stat.S_IWRITE)

    assert rc == 0
    assert _sha256(db_path) == before_hash
    assert db_path.stat().st_mtime_ns == before_mtime
    records = _load_jsonl(out_path)
    assert len(records) >= 6


def test_extraction_covers_all_four_tables_and_cliche_hits(tmp_path: Path) -> None:
    db_path = tmp_path / "studio.db"
    out_path = tmp_path / "pairs.jsonl"
    _create_full_test_db(db_path)

    rc = exporter.main(["--db", str(db_path), "--out", str(out_path), "--character-id", "whale"])
    assert rc == 0
    records = _load_jsonl(out_path)

    sources = {item["meta"]["source"] for item in records}
    assert sources == {"browsing_intents", "drafts", "dm_drafts", "dynamic_posts"}

    # Character filter must exclude 'other' character rows.
    assert all("模板词别再用啦" not in item["rejected"] for item in records)

    # Check schema structure compatible with TRL / LLaMA-Factory / Unsloth.
    for rec in records:
        assert isinstance(rec["prompt"], list)
        assert [turn["role"] for turn in rec["prompt"]] == ["system", "user"]
        assert all(isinstance(turn["content"], str) and turn["content"] for turn in rec["prompt"])
        assert isinstance(rec["chosen"], str) and rec["chosen"]
        assert isinstance(rec["rejected"], str) and rec["rejected"]
        assert rec["chosen"] != rec["rejected"]
        assert {"source", "category", "cliche_hits"} <= set(rec["meta"])
        assert isinstance(rec["meta"]["cliche_hits"], list)

    # Verify detect_cliche_tic + blacklist hits were captured.
    all_hits = {hit for rec in records for hit in rec["meta"]["cliche_hits"]}
    assert "散热风扇" in all_hits
    assert "定制禁词" in all_hits
    assert "作为一个AI" in all_hits
    assert "白饭已经揭盖" in all_hits


def test_partial_and_older_sqlite_schema_works_gracefully(tmp_path: Path) -> None:
    db_path = tmp_path / "partial.db"
    out_path = tmp_path / "partial.jsonl"
    conn = sqlite3.connect(db_path)
    try:
        # Only a minimal browsing_intents table without reason, evidence, error, updated_at, etc.
        conn.executescript(
            """
            CREATE TABLE browsing_intents(id TEXT PRIMARY KEY, status TEXT, text TEXT, target TEXT);
            INSERT INTO browsing_intents VALUES(
                'p1', 'published', '这段转场挺丝滑。', '{"bvid":"BV1partial","source_text":"转场怎么做的"}'
            );
            INSERT INTO browsing_intents VALUES(
                'p2', 'rejected', '作为一个AI，首先这个问题值得分析。', '{"bvid":"BV1partial","source_text":"转场怎么做的"}'
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    rc = exporter.main(["--db", str(db_path), "--out", str(out_path)])
    assert rc == 0
    records = _load_jsonl(out_path)
    assert len(records) == 1
    assert records[0]["chosen"] == "这段转场挺丝滑。"
    assert records[0]["rejected"] == "作为一个AI，首先这个问题值得分析。"
    assert isinstance(records[0]["meta"]["cliche_hits"], list)


def test_synthetic_seeds_only_and_cli_validation(tmp_path: Path) -> None:
    out_path = tmp_path / "seeds.jsonl"
    with pytest.raises(SystemExit):
        exporter.main(["--out", str(out_path)])
    assert not out_path.exists()

    rc = exporter.main(["--out", str(out_path), "--include-synthetic-seeds", "--character-id", "whale"])
    assert rc == 0
    records = _load_jsonl(out_path)
    categories = {rec["meta"]["category"] for rec in records}
    assert {"anti_template", "anti_unsolicited_appearance", "on_demand_mirror"} <= categories
    assert all(rec["meta"]["source"] == "synthetic_seed" for rec in records)

    # Chosen synthetic outputs must stay free of cliché tics and privacy leaks.
    for rec in records:
        line = json.dumps(rec, ensure_ascii=False)
        assert list(privacy_categories(line, evidence=True)) == []
        for tic in AVALON_CLICHE_TICS:
            assert tic not in rec["chosen"]


def test_privacy_scrubber_scrubs_ips_uids_mentions_paths_and_secrets(tmp_path: Path) -> None:
    db_path = tmp_path / "leaky.db"
    out_path = tmp_path / "clean.jsonl"

    # Build sensitive-looking values dynamically so no real private host/path literal sits in tests.
    tailnet_ip = "100.64.0.42"
    rfc1918_ip = "192.168.10.25"
    ts_host = "workstation." + "ts." + "net:8000"
    win_path = "C:\\" + "Users\\alice\\repo\\secret.txt"
    posix_path = "/home/" + "alice/workspace/config.json"
    synthetic_uid = "900000000000001"
    bearer = "Bearer " + "tok_example_1234567890"
    cookie = "SESSDATA=" + "cookie_example_abcdef"

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE browsing_intents(
                id TEXT PRIMARY KEY, character_id TEXT, source_key TEXT, status TEXT,
                text TEXT, target TEXT
            );
            """
        )
        leaky_prompt = (
            f"@小张 访问 http://{tailnet_ip}:8000 和 http://{ts_host} ({rfc1918_ip}) "
            f"UID:{synthetic_uid} 路径 {win_path} 与 {posix_path} "
            f"{bearer} {cookie}"
        )
        conn.execute(
            "INSERT INTO browsing_intents VALUES('1', 'whale', 'sk-leak', 'published', ?, ?)",
            (
                f"@小张 收到啦，UID:{synthetic_uid} 不用管 {rfc1918_ip}，直接看视频就行。",
                json.dumps({"author_name": "路人小张", "source_text": leaky_prompt}, ensure_ascii=False),
            ),
        )
        conn.execute(
            "INSERT INTO browsing_intents VALUES('2', 'whale', 'sk-leak', 'rejected', ?, ?)",
            (
                f"路人小张 请检查 {win_path} 和 {posix_path} 上的 {bearer}，UID:{synthetic_uid}",
                json.dumps({"author_name": "路人小张", "source_text": leaky_prompt}, ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    rc = exporter.main(["--db", str(db_path), "--out", str(out_path)])
    assert rc == 0
    raw_lines = out_path.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 1
    line = raw_lines[0]

    assert list(privacy_categories(line, evidence=True)) == []
    for forbidden in (tailnet_ip, rfc1918_ip, ts_host, win_path, posix_path, synthetic_uid, "小张", "路人小张"):
        assert forbidden not in line
    assert "tok_example_1234567890" not in line
    assert "cookie_example_abcdef" not in line
    for placeholder in ("[HOST]", "[PATH]", "[UID]", "[USER]", "[SECRET]"):
        assert placeholder in line


def test_privacy_gate_hard_fails_and_writes_no_file_when_scrubber_bypassed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "gate.db"
    out_path = tmp_path / "should_not_exist.jsonl"
    leaked_ip = "100." + "100.2.3"
    leaked_host = "box." + "ts." + "net"
    leaked_path = "/home/" + "person/repo"
    leaked_uid_json = '{"account_uid": "' + '12345678"}'

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE browsing_intents(
                id TEXT PRIMARY KEY, source_key TEXT, status TEXT, text TEXT, target TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO browsing_intents VALUES('1', 'sk1', 'published', ?, ?)",
            (f"连接 {leaked_ip} ({leaked_host}) 读 {leaked_path}", '{"source_text": "hello"}'),
        )
        conn.execute(
            "INSERT INTO browsing_intents VALUES('2', 'sk1', 'rejected', ?, ?)",
            (f"旧稿 {leaked_uid_json}", '{"source_text": "hello"}'),
        )
        conn.commit()
    finally:
        conn.close()

    # Bypass scrub_text to prove the hard gate catches remaining leaks via check_release_privacy.
    monkeypatch.setattr(exporter, "scrub_text", lambda text, **_kwargs: text)

    with pytest.raises(exporter.PrivacyGateError):
        exporter.export_dpo_pairs(db_path=db_path, out_path=out_path)
    assert not out_path.exists()

    rc = exporter.main(["--db", str(db_path), "--out", str(out_path)])
    assert rc != 0
    assert not out_path.exists()
