"""Question classification and pending-obligation guards for shared interaction policy."""

from __future__ import annotations

import re
import unicodedata

from ..core.models import InteractionSignals


def _normalized(text):
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", text or "").casefold())


# Conservative fallbacks for endpoints without structured semantic input.
# Never use partial matches to veto a sentence containing additional information.
_ACK = re.compile(
    r"(?>嗯+|噢+|哦+|啊+|好+[的吧哒呀嘞]?|行吧?|对[啊呀的]?|是[啊呀的]|确实|没错|同意|"
    r"有道理|我也是|懂了|收到|知道了|明白了|谢+你?|多谢|不客气|辛苦了|再见|拜拜|晚安|"
    r"哈{2,}|笑死我了|ok(?:ay)?|yes|yep|thanks?|agreed|exactly)+"
)
_QUESTION = re.compile(r"[?？]|(?:吗|么|呢|嘛|如何|怎么回事|为什么|怎么样|多少|谁|在哪)[。！!…\s]*$")
_CLAUSE_SPLIT = re.compile(r"(?<=[，,。！？!?;；\n…~～])")
_CONCRETE_INFO = re.compile(
    r"\d|第[一二三四五六七八九十两百千万]|"
    r"(?:为什么|为何|怎么[做算弄办回事实现选用解决处理写画装调改查测分]|怎样|如何|在哪|哪里|哪儿|哪个|哪些|哪种|谁|多久|多少|几点|还是)"
)
_PHATIC_QUESTION_CLAUSE = re.compile(
    r"^(?:那|所以|不过|可是|但是|话说|其实|顺便)?(?:"
    r"(?:你|您|大家|咱|咱们)?(?:"
    r"觉得(?:呢|怎么样|如何|对吗|对不对|行吗|可以吗|好不好|是不是|好吗)|"
    r"怎么(?:看|想|说|样)(?:呢|呀|啊)?|"
    r"说(?:呢|是吧|对吧|是不是|对不对|对吗|是吗|行不行|好不好)|"
    r"(?:同不同意|同意吗|认同吗|赞同吗)|"
    r"是(?:不是|吧|吗|这样吧|这个理吧|不是这个理)|"
    r"对(?:不对|吧|吗)|"
    r"行(?:不行|吗)|可以吗|好不好|好吗|怎么样|如何|真的吗|真的假的|不会吧|然后呢"
    r")|"
    r"(?:还有|还能|能不?能|可以)(?:再)?(?:有|来|整|编|讲|说|给|换|续)?(?:"
    r"一?[个句段波次发番]|更[\u4e00-\u9fff]{1,2}的?|别的|其他|其它|类似的?|新[的梗]?"
    r"){0,2}(?:吗|么|呢|不|嘛)?|"
    r"(?:也?太|真|好|挺|超)[\u4e00-\u9fff]{1,3}了(?:吧|吗|呢)"
    r")(?:呀|啊|呢|吧|嘛)*$"
)
_ORDINAL_NUMBER = re.compile(r"第\d+(?:\.\d+)?")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _ack(text: str) -> bool:
    normalized = _normalized(text)
    return bool(_ACK.fullmatch(normalized)) or (
        not normalized and bool(text.strip()) and any(unicodedata.category(ch) == "So" for ch in text)
    )


def _clauses(text: str) -> list[str]:
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(text or "") if part.strip()]
    return parts or ([text.strip()] if (text or "").strip() else [])


def _numbers(text: str) -> set[str]:
    return set(_NUMBER.findall(unicodedata.normalize("NFKC", text or "")))


def _parameter_numbers(text: str) -> set[str]:
    cleaned = _ORDINAL_NUMBER.sub("", unicodedata.normalize("NFKC", text or ""))
    return set(_NUMBER.findall(cleaned))


def _history_numbers(history) -> set[str]:
    found: set[str] = set()
    for item in history or ():
        if isinstance(item, str):
            found |= _numbers(item)
        elif isinstance(item, dict):
            for field in ("body", "contribution", "evidence"):
                value = item.get(field)
                if isinstance(value, str) and value:
                    found |= _numbers(value)
    return found


def _question_context(text: str, *, history=()) -> tuple[list[str], list[str], str]:
    clauses = _clauses(text)
    question_clauses = [clause for clause in clauses if _QUESTION.search(clause)]
    non_question_clauses = [clause for clause in clauses if not _QUESTION.search(clause)]
    parent = next((h for h in (history or ()) if isinstance(h, dict) and h.get("parent")), None)
    context_text = " ".join(
        [*non_question_clauses, str(parent.get("body") or "") if parent else ""]
    )
    return question_clauses, non_question_clauses, context_text


def _is_phatic_question_clause(clause: str, *, context_text: str = "") -> bool:
    norm = _normalized(clause)
    if not norm:
        return False
    if _PHATIC_QUESTION_CLAUSE.fullmatch(norm):
        return True
    if _CONCRETE_INFO.search(clause):
        return False
    ctx_norm = _normalized(context_text)
    if ctx_norm and len(norm) <= 16:
        for length in (4, 3, 2):
            for i in range(len(norm) - length + 1):
                span = norm[i : i + length]
                if span in ctx_norm and span not in {"还有", "还能", "可以", "觉得", "怎么", "不是", "不对"}:
                    candidate = norm[:i] + norm[i + length :]
                    if candidate and _PHATIC_QUESTION_CLAUSE.fullmatch(candidate):
                        return True
    return False


def _has_concrete_question_info(text: str, *, history=()) -> bool:
    """Check whether any non-phatic question clause carries concrete interrogative or numeric detail."""
    question_clauses, _, context_text = _question_context(text, history=history)
    return any(
        _CONCRETE_INFO.search(clause) and not _is_phatic_question_clause(clause, context_text=context_text)
        for clause in question_clauses
    )


def _has_new_concrete_question_evidence(text: str, *, history=()) -> bool:
    """True when text introduces new numeric measurements/parameters not already in history
    and any explicit question clause is substantive rather than purely phatic."""
    if not (_parameter_numbers(text) - _history_numbers(history)):
        return False
    question_clauses, _, context_text = _question_context(text, history=history)
    if not question_clauses:
        return True
    return any(not _is_phatic_question_clause(clause, context_text=context_text) for clause in question_clauses)


def _text_question_kind(text: str, *, history=()) -> str:
    """Classify text questions as 'substantive', 'phatic', or 'none' by clause semantics and context."""
    question_clauses, non_question_clauses, context_text = _question_context(text, history=history)
    if not question_clauses:
        return "none"
    if any(not _is_phatic_question_clause(clause, context_text=context_text) for clause in question_clauses):
        return "substantive"
    if any(_CONCRETE_INFO.search(clause) for clause in non_question_clauses):
        return "substantive"
    return "phatic"


def _is_substantive_question(
    text: str,
    signal: InteractionSignals,
    *,
    has_exchange: bool,
    previously_closed: bool = False,
    correction: bool = False,
    prior_pending: bool = False,
    history=(),
    public: bool = False,
    has_thread_exchange: bool | None = None,
) -> bool:
    """Single source of truth for substantive inquiry across continuation, review and decide.

    `prior_pending` represents previously established obligations (ledger or caller) only,
    never the current turn's model-reported `signal.pending`.
    """
    if signal.question is False:
        return False
    kind = _text_question_kind(text, history=history)
    grounded_override = bool(prior_pending or correction or signal.emotion_changed)
    if kind == "phatic":
        if (has_exchange or (public and signal.novelty is False)) and not grounded_override:
            return False
        if signal.question is None:
            return False
    thread_exchange = has_exchange if has_thread_exchange is None else has_thread_exchange
    new_evidence = _has_new_concrete_question_evidence(text, history=history)
    no_novelty_guard = bool(
        signal.novelty is False
        and not grounded_override
        and not new_evidence
        and (
            previously_closed
            or (public and (thread_exchange or not _has_concrete_question_info(text, history=history)))
        )
    )
    if signal.question is True:
        return not no_novelty_guard
    if kind != "substantive":
        return False
    return not no_novelty_guard


def _accepts_declared_pending(
    signal: InteractionSignals,
    *,
    public: bool,
    addressed: bool,
    previously_closed: bool,
    fresh: bool,
    independent: bool,
    correction: bool,
    phatic_followup: bool,
    ack: bool,
    emotion_changed: bool,
    desire: float | None,
) -> bool:
    """Validate whether a current-turn model-reported `signal.pending` may open a new obligation."""
    if not signal.pending:
        return False
    if not public:
        return True
    if not (addressed or independent) or signal.relevant is False or desire == 0:
        return False
    grounded_shift = bool(independent or correction or emotion_changed)
    if signal.novelty is False and not (correction or emotion_changed):
        return False
    if phatic_followup and not grounded_shift:
        return False
    if ack and not grounded_shift:
        return False
    if previously_closed and not (fresh or independent):
        return False
    return True
