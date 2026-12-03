"""Ingestion owns persistence/checkpoints; provider adapters stay stateless."""
from datetime import timedelta
import hashlib
import json
from urllib.parse import quote, urlsplit
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .domain import SourceError, identity_key, normalize_doi, normalize_issn, safe_public_link
from .http import SafeHttpClient
from .models import Journal, Paper, RunLog, SourceCheckpoint, Subscription
from . import sources
from .publication_dates import effective_date, merge_publication_dates

def make_client():
    return SafeHttpClient(ca_bundle=settings.DIGEST_CA_BUNDLE, delay=settings.DIGEST_REQUEST_DELAY,
                          direct_hosts=settings.DIGEST_DIRECT_HOSTS)

def upsert_paper(candidate, *, journal=None, now=None):
    now = now or timezone.now()
    candidate.published_at = effective_date(candidate.published_at, candidate.metadata)
    if not candidate.title.strip():
        return None, False
    if candidate.source == "scopus" and str(candidate.source_id).isdigit():
        candidate.metadata = {**candidate.metadata, "scopus_id": str(candidate.source_id)}
    doi = normalize_doi(candidate.doi)
    issns = list(dict.fromkeys(normalize_issn(v) for v in candidate.issns if normalize_issn(v)))
    if journal and not issns:
        issns = [journal.issn]
    if journal is None:
        journal = Journal.objects.filter(issn__in=issns).first()
        if journal is None:
            journal = next((j for j in Journal.objects.all() if set(j.issn_aliases) & set(issns)), None)
    # If a provider supplies a contradictory ISSN, do not assign the queried journal.
    if journal and candidate.issns and not ({journal.issn, *journal.issn_aliases} & set(issns)):
        journal = None
    key = identity_key(doi=doi, title=candidate.title, journal_name=journal.name if journal else candidate.journal_name)
    canonical_url = "https://doi.org/" + quote(doi, safe="/") if doi else safe_public_link(candidate.url)
    with transaction.atomic():
        known = Paper.objects.filter(doi=doi).first() if doi else None
        if known is None and (journal or candidate.journal_name) and len(candidate.title.strip()) >= 20:
            equivalents = Paper.objects.filter(title__iexact=candidate.title)
            equivalents = equivalents.filter(journal=journal) if journal else equivalents.filter(journal_name__iexact=candidate.journal_name)
            if doi:
                equivalents = equivalents.filter(doi__isnull=True)
            matches = list(equivalents[:2])
            if len(matches) == 1 and not matches[0].metadata.get("is_demo"):
                known = matches[0]
                if doi and not known.doi:
                    known.doi, known.identity_key = doi, key
                    known.save(update_fields=["doi", "identity_key"])
        if known is not None:
            key = known.identity_key
        paper, created = Paper.objects.get_or_create(identity_key=key, defaults={"doi": doi or None, "title": candidate.title,
            "first_seen_at": now, "journal": journal, "journal_name": candidate.journal_name or (journal.name if journal else ""),
            "issns": issns, "authors": candidate.authors, "published_at": candidate.published_at,
            "abstract": candidate.abstract, "url": canonical_url, "sources": [candidate.source],
            "metadata": candidate.metadata, "article_type": candidate.article_type,
            "fulltext_status": Paper.FulltextStatus.ABSTRACT if candidate.abstract else Paper.FulltextStatus.METADATA})
        if not created:
            dates = merge_publication_dates(paper.metadata.get("publication_dates", {}),
                                            candidate.metadata.get("publication_dates", {}))
            merged_metadata = {**paper.metadata, **candidate.metadata, "publication_dates": dates}
            paper.published_at = effective_date(paper.published_at, merged_metadata)
            candidate.published_at = effective_date(candidate.published_at, merged_metadata)
            paper.sources = list(dict.fromkeys(paper.sources + [candidate.source]))
            if len(candidate.abstract) > len(paper.abstract):
                paper.abstract = candidate.abstract
            if len(candidate.authors) > len(paper.authors):
                paper.authors = candidate.authors
            if candidate.published_at and (paper.published_at is None or candidate.published_at < paper.published_at):
                paper.published_at = candidate.published_at
            if paper.journal_id is None and journal:
                paper.journal = journal
            paper.issns = list(dict.fromkeys(paper.issns + issns))
            if doi:
                paper.url = canonical_url
            if paper.abstract and paper.fulltext_status == Paper.FulltextStatus.METADATA:
                paper.fulltext_status = Paper.FulltextStatus.ABSTRACT
            # Store identifiers and provenance, never request params or raw headers.
            paper.metadata = merged_metadata
            if candidate.article_type in {"editorial", "erratum", "correction", "retraction", "paratext"}:
                paper.article_type = candidate.article_type
            paper.save()
    return paper, created

def collection_queries(*, historical=False):
    journal_ids = set(Subscription.objects.filter(enabled=True, owner__is_active=True,
        mode__in=[Subscription.Mode.JOURNALS, Subscription.Mode.COMBINED]).values_list("journals__pk", flat=True))
    journals = Journal.objects.filter(enabled=True).filter(Q(pk__in=journal_ids) | Q(is_top=True))
    queries = [(journal, ()) for journal in journals]
    if historical:
        # Search AND profiles in their journals by topic, not just the first pages of all journal content.
        combined = {}
        for sub in Subscription.objects.filter(enabled=True, owner__is_active=True, mode=Subscription.Mode.COMBINED).prefetch_related('journals'):
            words = tuple(sorted({str(v).strip() for v in sub.keywords if str(v).strip()}))
            if words:
                for journal in sub.journals.filter(enabled=True):
                    combined[(journal.pk, words)] = (journal, words)
        journal_only = set(Subscription.objects.filter(enabled=True, owner__is_active=True,
            mode=Subscription.Mode.JOURNALS).values_list('journals__pk', flat=True))
        combined_ids = {key[0] for key in combined}
        queries = [(j, words) for j, words in queries if j.pk not in combined_ids or j.pk in journal_only or j.is_top]
        queries.extend(combined.values())
    phrases = set()
    for sub in Subscription.objects.filter(enabled=True, owner__is_active=True, mode=Subscription.Mode.KEYWORDS):
        phrases.update(str(v).strip() for v in sub.keywords if str(v).strip())
    queries += [(None, (phrase,)) for phrase in sorted(phrases)]
    return queries

def collect_papers(*, now=None, client=None, allowed_providers=None, historical_since=None):
    now = now or timezone.now()
    client = client or make_client()
    totals = {"created": 0, "updated": 0, "failed_sources": 0, "partial_sources": 0, "skipped_sources": 0, "requests": 0}
    blocked = set()
    for journal, keywords in collection_queries(historical=historical_since is not None):
        providers = journal.providers if journal else ["crossref", "openalex", "scopus"]
        for provider in providers:
            if allowed_providers is not None and provider not in allowed_providers:
                continue
            if provider == "rss" and (not journal or not journal.rss_url):
                continue
            if provider == "scopus" and not settings.ELSEVIER_API_KEY:
                continue
            connection_key = (provider, urlsplit(journal.rss_url).hostname if provider == "rss" else "shared")
            if connection_key in blocked:
                totals["skipped_sources"] += 1
                continue
            signature = json.dumps([journal.pk if journal else None, list(keywords), "historical"], ensure_ascii=False) if historical_since is not None else json.dumps([journal.pk if journal else None, list(keywords)], ensure_ascii=False)
            key = hashlib.sha256(signature.encode()).hexdigest()
            checkpoint, _ = SourceCheckpoint.objects.get_or_create(source=provider, query_key=key,
                defaults={"query_label": journal.name if journal else "; ".join(keywords)})
            since = historical_since if historical_since is not None else (checkpoint.last_success_at or now) - timedelta(days=7)
            checkpoint.last_attempt_at = now
            checkpoint.save(update_fields=["last_attempt_at"])
            log = RunLog.objects.create(operation="collect", source=provider)
            before = getattr(client, "requests_count", 0)
            try:
                common = dict(client=client, since=since, until=now)
                args = dict(issn=journal.issn if journal else "", keywords=keywords, max_pages=settings.DIGEST_PROVIDER_MAX_PAGES)
                if provider == "crossref":
                    publication_since = historical_since if historical_since is not None else now-timedelta(days=settings.DIGEST_MAX_PUBLICATION_AGE_DAYS)
                    historical_options = {"historical": True} if historical_since is not None else {}
                    result = sources.fetch_crossref(**common, **args, mailto=settings.CROSSREF_MAILTO,
                        publication_since=publication_since, **historical_options)
                elif provider == "openalex":
                    result = sources.fetch_openalex(**common, **args, api_key=settings.OPENALEX_API_KEY)
                elif provider == "scopus":
                    result = sources.fetch_scopus(**common, **args, api_key=settings.ELSEVIER_API_KEY, inst_token=settings.ELSEVIER_INST_TOKEN)
                elif provider == "rss":
                    result = sources.fetch_rss(**common, url=journal.rss_url)
                else:
                    raise SourceError("invalid_provider", "未知数据源")
                counts = {"created": 0, "updated": 0}
                for candidate in result.papers:
                    paper, created = upsert_paper(candidate, journal=journal, now=now)
                    if paper:
                        counts["created" if created else "updated"] += 1
                if result.completed:
                    checkpoint.last_success_at = now
                    checkpoint.error_kind = ""
                    log.status = "success" if result.papers else "empty"
                else:
                    checkpoint.error_kind = "incomplete_pagination"
                    log.status = "partial"
                    totals["partial_sources"] += 1
                checkpoint.save()
                log.counts = {**counts, "requests": result.requests_count, "papers": len(result.papers)}
                totals["created"] += counts["created"]
                totals["updated"] += counts["updated"]
            except SourceError as exc:
                checkpoint.error_kind = exc.kind
                checkpoint.save(update_fields=["error_kind"])
                log.status, log.error_kind = "failed", exc.kind
                totals["failed_sources"] += 1
                if exc.kind in {"tls_error", "authentication_error", "connection_error", "rate_limited"}:
                    blocked.add(connection_key)
            except (ValueError, TypeError, KeyError):
                checkpoint.error_kind = "parse_error"
                checkpoint.save(update_fields=["error_kind"])
                log.status, log.error_kind = "failed", "parse_error"
                totals["failed_sources"] += 1
            finally:
                log.finished_at = timezone.now()
                count = getattr(client, "requests_count", 0) - before
                totals["requests"] += count
                log.counts = {**log.counts, "requests": count or log.counts.get("requests", 0)}
                log.save()
    return totals
