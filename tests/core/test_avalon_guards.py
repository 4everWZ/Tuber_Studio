import pytest

from tuber_studio.core.text import (
    assess_avalon_risk,
    comment_body_issue,
    detect_sampling_jargon,
    operation_output_diagnostics,
    validate_comment_body,
)


def test_sampling_jargon_flagged_in_diagnostics_and_comment_validation():
    sample = "162秒那六块牌子感觉采样没给准数，抽帧里没看清"
    hits = detect_sampling_jargon(sample)
    assert "采样没给准数" in hits
    assert "抽帧" in hits
    assert "162秒" in hits

    diag = operation_output_diagnostics(sample)
    assert diag["needs_review"] is True
    assert diag["sampling_jargon"]

    assert comment_body_issue(sample) is not None
    with pytest.raises(ValueError, match="采样|裸秒数"):
        validate_comment_body(sample)

    # Normal human phrasing and mm分ss秒 timestamps stay clean.
    clean = "2分42秒那几块牌子有点意思，等了两秒才看出来"
    assert detect_sampling_jargon(clean) == []
    assert operation_output_diagnostics(clean)["needs_review"] is False
    assert validate_comment_body(clean) == clean


@pytest.mark.parametrize("caption", [
    "同一道题，3.6秒对81秒，差距真不小。",
    "同一个场景，120 秒 VS 90 秒。",
    "这锅汤足足等了 180 秒。",
])
def test_elapsed_time_is_not_a_video_coordinate(caption):
    assert validate_comment_body(caption) == caption
    assert not operation_output_diagnostics(caption)["sampling_jargon"]


def test_elapsed_time_does_not_hide_a_separate_timestamp_or_sampling_terms():
    body = "90秒比120秒快，150秒那一帧能看出抽帧痕迹。"
    assert detect_sampling_jargon(body) == ["抽帧", "150秒"]
    assert detect_sampling_jargon("90秒到120秒的镜头转得太快。") == ["90秒", "120秒"]


def test_assess_avalon_risk():
    short_clean = assess_avalon_risk("这段切镜挺丝滑的，看乐了", kind="reply_public", same_bv_recent_count=0)
    assert short_clean["flagged"] is False
    assert short_clean["level"] == "low"

    too_long = assess_avalon_risk("a" * 46, kind="reply_public", same_bv_recent_count=0)
    assert too_long["flagged"] is True
    assert "length_over_45" in too_long["reasons"]

    combative = assess_avalon_risk("这也能糊弄过去简直想骂人", kind="reply_public", same_bv_recent_count=0)
    assert combative["flagged"] is True
    assert combative["level"] == "high"
    assert "combative_word" in combative["reasons"]
    assert set(combative["combative_words"]) >= {"糊弄", "骂"}

    burst = assess_avalon_risk("确实好看", kind="reply_public", same_bv_recent_count=2)
    assert burst["flagged"] is True
    assert "same_bv_burst" in burst["reasons"]
