"""Fetch metadata for representative papers entered in research profiles."""
import json
from urllib.parse import quote

from django.core.management.base import BaseCommand
from django.utils import timezone

from digest.analysis import extract_reference_dois
from digest.domain import SourceError, normalize_doi
from digest.ingestion import make_client, upsert_paper
from digest.models import Paper, ResearchArea, ResearchProfile, RunLog
from digest import sources


stop_errors = {"tls_error", "authentication_error", "connection_error", "rate_limited"}


def _reference_texts():
    for text in ResearchArea.objects.values_list("representative_papers", flat=True):
        yield text or ""
    for text in ResearchProfile.objects.values_list("representative_papers", flat=True):
        yield text or ""


def _reference_dois():
    result = []
    seen = set()
    for text in _reference_texts():
        for doi in extract_reference_dois(text):
            if doi not in seen:
                seen.add(doi)
                result.append(doi)
    return result


def ingest_references(*, client=None, now=None):
    """Fetch and persist Crossref metadata without triggering analysis or email."""
    client = client or make_client()
    now = now or timezone.now()
    totals = {"created": 0, "updated": 0, "skipped": 0, "failed": 0, "requests": 0}
    for doi in _reference_dois():
        existing = Paper.objects.filter(doi=doi).first()
        if existing and existing.abstract:
            totals["skipped"] += 1
            continue
        log = RunLog.objects.create(operation="reference", source="crossref")
        totals["requests"] += 1
        try:
            data = client.get_json(f"https://api.crossref.org/works/{quote(doi, safe='/')}")
            message = data.get("message") if isinstance(data, dict) else None
            if not isinstance(message, dict):
                log.status, log.error_kind = "empty", "empty_response"
                totals["skipped"] += 1
                continue
            returned_doi = normalize_doi(message.get("DOI", ""))
            if returned_doi != doi:
                log.status, log.error_kind = "failed", "metadata_mismatch"
                totals["failed"] += 1
                continue
            candidate = sources._crossref_paper(message)
            paper, created = upsert_paper(candidate, now=now)
            if not paper:
                log.status, log.error_kind = "failed", "empty_title"
                totals["failed"] += 1
                continue
            log.status = "success"
            totals["created" if created else "updated"] += 1
        except SourceError as exc:
            log.status, log.error_kind = "failed", exc.kind
            totals["failed"] += 1
            if exc.kind in stop_errors:
                break
        except (ValueError, TypeError, KeyError):
            log.status, log.error_kind = "failed", "parse_error"
            totals["failed"] += 1
        finally:
            log.counts = {"requests": 1}
            log.finished_at = timezone.now()
            log.save(update_fields=["status", "error_kind", "counts", "finished_at"])
    return totals


class Command(BaseCommand):
    help = "补充研究画像中代表论文的Crossref元数据；不会分析论文或发送邮件。"

    def handle(self, *args, **options):
        result = ingest_references()
        self.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True))
