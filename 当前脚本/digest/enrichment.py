"""Fetch missing abstracts only for shortlisted papers, without claiming full text."""
from urllib.parse import quote
from datetime import timedelta
from defusedxml import ElementTree
from django.conf import settings
from django.utils import timezone
from .domain import SourceError, clean_text, normalize_doi
from .ingestion import make_client
from .models import Paper, RunLog
from .sources import fetch_scopus_abstract

def article_abstract(content, *, expected_doi):
    try:
        root = ElementTree.fromstring(content)
    except Exception:
        raise SourceError("parse_error", "摘要接口未返回有效XML") from None
    core = next((node for node in root.iter() if node.tag.split("}")[-1] == "coredata"), root)
    returned = [normalize_doi(node.text) for node in core.iter() if node.tag.split("}")[-1] == "doi"]
    if returned and normalize_doi(expected_doi) not in returned:
        raise SourceError("identity_mismatch", "摘要响应DOI不一致")
    return next((clean_text(" ".join(node.itertext())) for node in core.iter() if node.tag.split("}")[-1] == "description"), "")

def ensure_abstract(paper, *, client=None, force=False):
    if paper.abstract or paper.fulltext_status == Paper.FulltextStatus.MISMATCH:
        return paper.abstract
    client = client or make_client()
    scopus_id = str(paper.metadata.get("scopus_id", ""))
    source = "scopus_abstract" if scopus_id and settings.ELSEVIER_API_KEY else "article_abstract"
    if not settings.ELSEVIER_API_KEY or (not scopus_id and not (paper.doi or "").startswith("10.1016/")):
        return ""
    now = timezone.now()
    previous_attempt = paper.metadata.get("abstract_last_attempt", "")
    if previous_attempt and not force:
        from django.utils.dateparse import parse_datetime
        previous = parse_datetime(previous_attempt)
        if previous and timezone.is_aware(previous) and previous > now-timedelta(hours=4):
            return ""
    paper.metadata = {**paper.metadata, "abstract_last_attempt": now.isoformat()}
    paper.save(update_fields=["metadata"])
    log = RunLog.objects.create(operation="abstract", source=source)
    before = getattr(client, "requests_count", 0)
    try:
        abstract = ""
        if scopus_id:
            try:
                abstract = fetch_scopus_abstract(client=client, scopus_id=scopus_id, api_key=settings.ELSEVIER_API_KEY, inst_token=settings.ELSEVIER_INST_TOKEN)
            except SourceError as exc:
                if exc.kind in {"tls_error", "connection_error", "authentication_error"} or not (paper.doi or "").startswith("10.1016/"):
                    raise
        if not abstract and (paper.doi or "").startswith("10.1016/"):
            headers = {"X-ELS-APIKey": settings.ELSEVIER_API_KEY, "Accept": "text/xml"}
            if settings.ELSEVIER_INST_TOKEN:
                headers["X-ELS-Insttoken"] = settings.ELSEVIER_INST_TOKEN
            payload = client.get_bytes("https://api.elsevier.com/content/article/doi/" + quote(paper.doi, safe="/"),
                                       params={"view": "META_ABS"}, headers=headers)
            abstract = article_abstract(payload, expected_doi=paper.doi)
        if abstract:
            paper.abstract = abstract
            if paper.fulltext_status == Paper.FulltextStatus.METADATA:
                paper.fulltext_status = Paper.FulltextStatus.ABSTRACT
            paper.save(update_fields=["abstract", "fulltext_status"])
        log.status = "success" if abstract else "empty"
        paper.metadata = {**paper.metadata, "abstract_error": ""}
        paper.save(update_fields=["metadata"])
        return abstract
    except SourceError as exc:
        log.status, log.error_kind = "failed", exc.kind
        paper.metadata = {**paper.metadata, "abstract_error": exc.kind}
        paper.save(update_fields=["metadata"])
        if exc.kind == "identity_mismatch":
            paper.fulltext_status = Paper.FulltextStatus.MISMATCH
            paper.save(update_fields=["fulltext_status"])
        return ""
    finally:
        log.counts = {"requests": getattr(client, "requests_count", 0)-before}
        log.finished_at = timezone.now()
        log.save()

def enrich_missing_abstracts(*, client=None, limit=None):
    """Share a bounded pre-matching enrichment pass across all members."""
    client = client or make_client()
    limit = settings.DIGEST_MAX_ABSTRACT_REQUESTS if limit is None else limit
    updated, attempted = 0, 0
    if not settings.ELSEVIER_API_KEY:
        return {"updated": 0, "attempted": 0}
    for paper in Paper.objects.filter(abstract="", first_seen_at__gte=timezone.now()-timedelta(days=7)).exclude(
            fulltext_status=Paper.FulltextStatus.MISMATCH).iterator(chunk_size=100):
        if attempted >= limit:
            break
        before = getattr(client, "requests_count", 0)
        if ensure_abstract(paper, client=client):
            updated += 1
        attempted += max(getattr(client, "requests_count", 0) - before, 0)
        if paper.metadata.get("abstract_error") in {"tls_error", "connection_error", "authentication_error", "rate_limited"}:
            break
    return {"updated": updated, "attempted": attempted}
