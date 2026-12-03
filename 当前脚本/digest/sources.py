"""Read-only scholarly source adapters.

Each adapter converts a provider response into :class:`PaperCandidate` objects.
Credentials are supplied by the caller and are never logged. Elsevier keys stay
in request headers; OpenAlex uses its documented API authentication parameter.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Iterable

from .domain import FetchResult, PaperCandidate, SourceError, clean_text, normalize_doi, normalize_issn, safe_public_link
from .publication_dates import date_evidence

try:  # The dependency is optional for metadata-only installations.
    import feedparser
except ImportError:  # pragma: no cover - exercised only in minimal installations
    feedparser = None


def _iso_date(value: datetime | date) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    return value.isoformat()


def _date_value(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, (date, datetime)):
        return value.date() if isinstance(value, datetime) else value
    if isinstance(value, (list, tuple)):
        if value and isinstance(value[0], (list, tuple)):
            value = value[0]
        try:
            parts = [int(part) for part in value[:3]]
            if len(parts) < 3:
                return None
            return date(parts[0], parts[1], parts[2])
        except (IndexError, TypeError, ValueError):
            return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text[: len("2026-01-01T00:00:00+00:00")], fmt).date()
        except ValueError:
            continue
    return None


def _authors(value: Any) -> list[str]:
    if isinstance(value, list):
        result = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("given", "") + (" " if item.get("given") and item.get("family") else "") + item.get("family", "")
                result.append(clean_text(name or item.get("name", "")))
            else:
                result.append(clean_text(str(item)))
        return [v for v in result if v]
    text = clean_text(value)
    return [text] if text else []


def _next_page(result: dict, *, cursor: str, max_pages: int, page_number: int) -> tuple[str | None, bool]:
    meta = result.get("meta", {}) if isinstance(result, dict) else {}
    next_cursor = meta.get("next_cursor")
    if not next_cursor or next_cursor == cursor:
        return None, True
    if page_number >= max_pages:
        return next_cursor, False
    return str(next_cursor), True


def _crossref_date(item: dict) -> date | None:
    for key in ("published-online", "published", "issued"):
        found = _date_value(item.get(key, {}).get("date-parts") if isinstance(item.get(key), dict) else item.get(key))
        if found:
            return found
    return None


def _crossref_date_evidence(item):
    entries = []
    for key in ("published-online", "published", "issued"):
        value = item.get(key)
        entry = date_evidence(value.get("date-parts") if isinstance(value, dict) else value, field=key)
        if entry:
            entries.append(entry)
    return next((entry for entry in entries if entry["precision"] == "day"), entries[0] if entries else {})


def _crossref_paper(item: dict) -> PaperCandidate:
    issns = [normalize_issn(v) for v in item.get("ISSN", [])]
    issns = [v for v in issns if v]
    url = safe_public_link(item.get("URL", "")) or (f"https://doi.org/{normalize_doi(item.get('DOI', ''))}" if normalize_doi(item.get("DOI", "")) else "")
    return PaperCandidate(
        title=clean_text((item.get("title") or [""])[0]),
        doi=normalize_doi(item.get("DOI", "")),
        journal_name=clean_text(item.get("container-title", [""])[0] if item.get("container-title") else ""),
        issns=issns,
        authors=_authors(item.get("author", [])),
        published_at=_crossref_date(item),
        abstract=clean_text(item.get("abstract", "")),
        url=url,
        source="crossref",
        source_id=str(item.get("URL", "") or item.get("DOI", "")),
        metadata={"type": item.get("type", ""), "indexed": item.get("indexed", {}),
                  "publication_dates": {"crossref": _crossref_date_evidence(item)}},
        article_type=item.get("type", "journal-article"),
    )


def fetch_crossref(*, client, since: datetime, until: datetime, issn: str = "", keywords: tuple = (), mailto: str = "", max_pages: int = 20, publication_since: datetime | None = None, historical: bool = False) -> FetchResult:
    endpoint = f"https://api.crossref.org/journals/{normalize_issn(issn).replace('-', '')}/works" if normalize_issn(issn) else "https://api.crossref.org/works"
    cursor = "*"
    papers: list[PaperCandidate] = []
    requests_count = 0
    seen_cursors: set[str] = set()
    # Historical metadata can be reindexed in bulk. Limit the daily business
    # window independently of the index checkpoint, so archive updates do not
    # exhaust the page budget ahead of eligible new papers.
    filters = [f"until-pub-date:{_iso_date(until)}", "type:journal-article"]
    if not historical:
        filters[:0] = [f"from-index-date:{_iso_date(since)}", f"until-index-date:{_iso_date(until)}"]
    elif publication_since is None:
        publication_since = since
    if publication_since is not None:
        filters.append(f"from-pub-date:{_iso_date(publication_since)}")
    # Crossref rejects publication sorting together with cursor pagination.
    # Apply the publication window on the server and rank candidates locally.
    params_base = {"filter": ",".join(filters), "rows": 100, "cursor": cursor}
    if keywords:
        params_base["query.bibliographic"] = " OR ".join(f'"{str(word).strip()}"' for word in keywords if str(word).strip())
    if mailto:
        params_base["mailto"] = mailto
    completed = True
    for page_number in range(1, max_pages + 1):
        params = dict(params_base, cursor=cursor)
        data = client.get_json(endpoint, params=params)
        requests_count += 1
        message = data.get("message", {}) if isinstance(data, dict) else {}
        items = message.get("items", []) or []
        if not items:
            break
        for item in items:
            paper = _crossref_paper(item)
            # The API filter is by index date. Keep older publications that were
            # indexed during this window, but never include a future publication.
            if paper.published_at and paper.published_at > until.date():
                continue
            papers.append(paper)
        next_cursor = message.get("next-cursor")
        if not next_cursor:
            break
        if next_cursor == cursor or next_cursor in seen_cursors:
            completed = False
            break
        seen_cursors.add(cursor)
        cursor = str(next_cursor)
    else:
        completed = False
    return FetchResult(papers=papers, completed=completed, requests_count=requests_count)


def _openalex_abstract(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    words: list[tuple[int, str]] = []
    for word, positions in value.items():
        if isinstance(positions, list):
            words.extend((int(position), str(word)) for position in positions if isinstance(position, int))
    return clean_text(" ".join(word for _, word in sorted(words)))


def _openalex_paper(item: dict) -> PaperCandidate:
    primary = item.get("primary_location") or {}
    source = primary.get("source") or {}
    doi = normalize_doi(item.get("doi", ""))
    return PaperCandidate(
        title=clean_text(item.get("title", "")), doi=doi,
        journal_name=clean_text(source.get("display_name", "")),
        issns=[normalize_issn(v) for v in (source.get("issn") or []) if normalize_issn(v)],
        authors=_authors([{"name": (a.get("author") or {}).get("display_name", "")} for a in item.get("authorships", [])]),
        published_at=_date_value(item.get("publication_date")), abstract=_openalex_abstract(item.get("abstract_inverted_index")),
        url=safe_public_link(item.get("id", "")) or (f"https://doi.org/{doi}" if doi else ""), source="openalex",
        source_id=str(item.get("id", "")), metadata={"cited_by_count": item.get("cited_by_count", 0),
            "publication_dates": {"openalex": date_evidence(item.get("publication_date"), field="publication_date")}}, article_type=item.get("type", "journal-article"),
    )


def fetch_openalex(*, client, since: datetime, until: datetime, issn: str = "", keywords: tuple = (), api_key: str = "", max_pages: int = 20) -> FetchResult:
    source_id = ""
    requests_count = 0
    if issn:
        source_data = client.get_json("https://api.openalex.org/sources", params={"filter": f"issn:{normalize_issn(issn)}", "per-page": 1, **({"api_key": api_key} if api_key else {})})
        requests_count += 1
        source_items = source_data.get("results", []) if isinstance(source_data, dict) else []
        if not source_items:
            return FetchResult(papers=[], completed=True, requests_count=requests_count)
        source_id = str(source_items[0].get("id", "")).rsplit("/", 1)[-1]
        if not source_id:
            return FetchResult(papers=[], completed=True, requests_count=requests_count)
    filters = [f"from_publication_date:{_iso_date(since)}", f"to_publication_date:{_iso_date(until)}", "type:article"]
    if source_id:
        filters.append(f"primary_location.source.id:{source_id}")
    params_base = {"filter": ",".join(filters), "per_page": 100, "cursor": "*"}
    if keywords:
        params_base["search"] = " OR ".join(str(word).strip() for word in keywords if str(word).strip())
    if api_key:
        params_base["api_key"] = api_key
    cursor = "*"
    papers: list[PaperCandidate] = []
    completed = True
    seen_cursors: set[str] = set()
    for page_number in range(1, max_pages + 1):
        data = client.get_json("https://api.openalex.org/works", params=dict(params_base, cursor=cursor))
        requests_count += 1
        for item in data.get("results", []) if isinstance(data, dict) else []:
            papers.append(_openalex_paper(item))
        raw_next_cursor = (data.get("meta") or {}).get("next_cursor") if isinstance(data, dict) else None
        if raw_next_cursor and (str(raw_next_cursor) == cursor or str(raw_next_cursor) in seen_cursors):
            completed = False
            break
        next_cursor, should_continue = _next_page(data, cursor=cursor, max_pages=max_pages, page_number=page_number)
        if not should_continue:
            completed = False
            break
        if not next_cursor:
            break
        if next_cursor in seen_cursors:
            completed = False
            break
        seen_cursors.add(cursor)
        cursor = next_cursor
    return FetchResult(papers=papers, completed=completed, requests_count=requests_count)


def _scopus_query(*, issn: str, keywords: tuple, since: datetime, until: datetime) -> str:
    parts = [f"ISSN({normalize_issn(issn).replace('-', '')})"] if issn else []
    phrases = []
    for word in keywords:
        phrase = str(word).replace("\\", " ").replace('"', " ").strip()
        phrase = " ".join(phrase.split())
        if phrase:
            phrases.append(phrase)
    if phrases:
        parts.append("(" + " OR ".join(f'TITLE-ABS-KEY("{phrase}")' for phrase in phrases) + ")")
    parts.append(f"PUBYEAR AFT {since.year - 1} AND PUBYEAR BEF {until.year + 1}")
    return " AND ".join(parts)


def _scopus_paper(item: dict) -> PaperCandidate:
    doi = normalize_doi(item.get("prism:doi", ""))
    links = item.get("link") or []
    url = safe_public_link(links[0].get("@href", "") if links and isinstance(links[0], dict) else "")
    return PaperCandidate(title=clean_text(item.get("dc:title", "")), doi=doi, journal_name=clean_text(item.get("prism:publicationName", "")), issns=[normalize_issn(item.get("prism:issn", ""))] if normalize_issn(item.get("prism:issn", "")) else [], authors=_authors(item.get("dc:creator", "")), published_at=_date_value(item.get("prism:coverDate")), url=url, source="scopus", source_id=str(item.get("dc:identifier", "")).replace("SCOPUS_ID:", ""), metadata={"citedby_count": item.get("citedby-count", "0"), "publication_dates": {"scopus": date_evidence(item.get("prism:coverDate"), field="coverDate")}})


def fetch_scopus(*, client, since: datetime, until: datetime, issn: str = "", keywords: tuple = (), api_key: str = "", inst_token: str = "", max_pages: int = 20) -> FetchResult:
    if not api_key:
        raise SourceError("missing_credentials", "Scopus API key is not configured")
    headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}
    if inst_token:
        headers["X-ELS-Insttoken"] = inst_token
    query = _scopus_query(issn=issn, keywords=keywords, since=since, until=until)
    papers: list[PaperCandidate] = []
    requests_count = 0
    completed = True
    total_results = None
    for page_number in range(max_pages):
        params = {"query": query, "count": 25, "start": page_number * 25, "sort": "-coverDate"}
        data = client.get_json("https://api.elsevier.com/content/search/scopus", params=params, headers=headers)
        requests_count += 1
        payload = data.get("search-results", {}) if isinstance(data, dict) else {}
        total_results = int(payload.get("opensearch:totalResults", 0) or 0)
        for item in payload.get("entry", []) or []:
            if item.get("error"):
                continue
            paper = _scopus_paper(item)
            if paper.published_at and not (since.date() <= paper.published_at <= until.date()):
                continue
            papers.append(paper)
        if not payload.get("entry") or len(papers) >= total_results or len(payload.get("entry", [])) < 25:
            break
    else:
        completed = False
    return FetchResult(papers=papers, completed=completed, requests_count=requests_count)


def fetch_scopus_abstract(*, client, scopus_id: str, api_key: str, inst_token: str = "") -> str:
    if not api_key:
        raise SourceError("missing_credentials", "Scopus API key is not configured")
    headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}
    if inst_token:
        headers["X-ELS-Insttoken"] = inst_token
    data = client.get_json(f"https://api.elsevier.com/content/abstract/scopus_id/{scopus_id}", params={"view": "META_ABS"}, headers=headers)
    response = data.get("abstracts-retrieval-response", {}) if isinstance(data, dict) else {}
    return clean_text((response.get("coredata") or {}).get("dc:description", ""))


def _feed_datetime(entry: Any) -> date | None:
    for key in ("published_parsed", "updated_parsed"):
        value = entry.get(key)
        if value:
            try:
                return datetime(*value[:6], tzinfo=timezone.utc).date()
            except (TypeError, ValueError):
                continue
    return None


def fetch_rss(*, client, url: str, since: datetime, until: datetime) -> FetchResult:
    payload = client.get_bytes(url, max_bytes=8 * 1024 * 1024)
    if feedparser is None:
        raise SourceError("dependency_missing", "feedparser is not installed")
    parsed = feedparser.parse(payload)
    entries = list(getattr(parsed, "entries", []) or [])
    if getattr(parsed, "bozo", False) and not entries:
        raise SourceError("parse_error", "RSS feed could not be parsed")
    papers: list[PaperCandidate] = []
    for entry in entries:
        published = _feed_datetime(entry)
        if published and not (since.date() <= published <= until.date()):
            continue
        links = [entry.get("link", ""), entry.get("id", ""), entry.get("dc_identifier", "")]
        doi = next((normalize_doi(value) for value in links if normalize_doi(value)), "")
        link = next((safe_public_link(value) for value in links if safe_public_link(value)), "")
        authors = _authors(entry.get("authors", [])) or _authors(entry.get("author", ""))
        abstract = entry.get("summary", "") or entry.get("description", "")
        papers.append(PaperCandidate(title=clean_text(entry.get("title", "")), doi=doi, journal_name=clean_text(getattr(parsed, "feed", {}).get("title", "") if hasattr(getattr(parsed, "feed", {}), "get") else ""), authors=authors, published_at=published, abstract=clean_text(abstract), url=link, source="rss", source_id=str(entry.get("id", "") or entry.get("link", ""))))
    return FetchResult(papers=papers, completed=True, requests_count=1)
