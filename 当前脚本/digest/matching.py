"""Pure subscription evaluation: journal AND topic, union across subscriptions."""
import re
from .domain import normalize_issn

def phrase_matches(text: str, phrase: str) -> bool:
    phrase = phrase.strip().casefold()
    if not phrase:
        return False
    pattern = re.escape(phrase).replace(r"\ ", r"\s+")
    return re.search(r"(?<!\w)" + pattern + r"(?!\w)", text.casefold()) is not None

def match_subscription(*, title: str, abstract: str, paper_issns: list[str], paper_journal_id: int | None,
                       mode: str, journal_ids: set[int], journal_issns: set[str], keywords: list[str], excluded_keywords: list[str]) -> tuple[bool, float, str]:
    text = f"{title}\n{abstract}"
    if any(phrase_matches(text, word) for word in excluded_keywords):
        return False, 0.0, "命中排除词"
    journal_match = paper_journal_id in journal_ids or bool({normalize_issn(v) for v in paper_issns} & journal_issns)
    matched = [word for word in keywords if phrase_matches(text, word)]
    if mode == "journals":
        accepted = journal_match
    elif mode == "keywords":
        accepted = bool(matched)
    else:
        accepted = journal_match and bool(matched)
    score = (1 if journal_match else 0) + len(matched) + sum(phrase_matches(title, word) for word in matched)
    reason = "关注期刊" if journal_match else "跨期刊主题"
    if matched:
        reason += "；匹配词组：" + "、".join(matched)
    return accepted, float(score), reason
