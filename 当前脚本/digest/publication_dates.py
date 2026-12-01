"""Preserve partial publisher dates; never invent a publication day."""
from calendar import monthrange
from datetime import date


def date_evidence(value, *, field):
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], (list, tuple)):
        value = value[0]
    if isinstance(value, (list, tuple)):
        text = "-".join(str(part).zfill(4 if index == 0 else 2) for index, part in enumerate(value[:3]))
    else:
        text = str(value or "")[:10]
    try:
        parts = [int(part) for part in text.split("-")]
        if len(parts) not in (1, 2, 3):
            return {}
        date(parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1)
    except (ValueError, TypeError):
        return {}
    return {"value": text, "precision": {1: "year", 2: "month", 3: "day"}[len(parts)], "field": field}


def effective_date(published_at, metadata):
    # Indexes may pad a publisher's month with 01. Do not upgrade this to an
    # exact day when the publisher itself only supplied a month/year.
    publisher = metadata.get("publication_dates", {}).get("crossref", {})
    value = publisher.get("value", "")
    if published_at and publisher.get("precision") in {"month", "year"}:
        padded = value + ("-01" if len(value) == 7 else "-01-01")
        if published_at.isoformat() == padded:
            published_at = None
    exact = []
    for item in metadata.get("publication_dates", {}).values():
        if item.get("precision") != "day":
            continue
        try:
            found = date.fromisoformat(item["value"])
        except (KeyError, ValueError, TypeError):
            continue
        if publisher.get("precision") in {"month", "year"} and found.isoformat() == value + ("-01" if len(value) == 7 else "-01-01"):
            continue
        if item.get("field") == "published-online":
            return found
        exact.append(found)
    return min(exact + ([published_at] if published_at else []), default=None)


def partial_evidence(metadata):
    values = metadata.get("publication_dates", {})
    for source in ("crossref", "scopus", "openalex"):
        item = values.get(source, {})
        if item.get("precision") in {"month", "year"}:
            return item
    return {}


def publication_label(*, published_at, metadata):
    exact = effective_date(published_at, metadata)
    if exact:
        return exact.isoformat()
    item = partial_evidence(metadata)
    if item:
        unit = "月" if item["precision"] == "month" else "年"
        return f"{item['value']}（仅精确到{unit}，具体日期待核实）"
    return "发表日期待核实"


def publication_window(*, published_at, metadata, since, until):
    exact = effective_date(published_at, metadata)
    if exact:
        return since <= exact <= until, ""
    item = partial_evidence(metadata)
    if item.get("precision") == "year":
        return False, "仅有年份，不能确定近期发表"
    if item.get("precision") == "month":
        year, month = map(int, item["value"].split("-"))
        overlaps = date(year, month, 1) <= until and date(year, month, monthrange(year, month)[1]) >= since
        return overlaps, "仅知出版月份与窗口重叠，具体出版日待核实；不保证近7天发表"
    return True, "发表日期未知，新发现条目，出版时间待核实"


def merge_publication_dates(existing, incoming):
    """Coarse re-indexing must not erase a provider's verified exact date."""
    result = dict(existing)
    for source, item in incoming.items():
        old = result.get(source, {})
        if not item or (old.get("precision") == "day" and item.get("precision") != "day"):
            continue
        result[source] = item
    return result
