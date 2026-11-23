import json
from urllib.parse import quote
from defusedxml import ElementTree
from django.conf import settings
from django.core.management.base import BaseCommand
from digest.domain import SourceError, normalize_doi
from digest.ingestion import make_client
from digest.sources import fetch_scopus_abstract

class Command(BaseCommand):
    help = "分别检查检索、摘要、全文接口，只输出状态与正文结构，不显示凭据/响应原文。"
    def add_arguments(self, parser):
        parser.add_argument("--doi", default="10.1016/j.powtec.2026.122450")
    def handle(self, *args, **options):
        if not settings.ELSEVIER_API_KEY:
            self.stdout.write(json.dumps({"configured": False, "status": "missing_credentials"}))
            return
        client = make_client()
        headers = {"X-ELS-APIKey": settings.ELSEVIER_API_KEY, "Accept": "application/json"}
        if settings.ELSEVIER_INST_TOKEN:
            headers["X-ELS-Insttoken"] = settings.ELSEVIER_INST_TOKEN
        scopus_id = ""
        try:
            data = client.get_json("https://api.elsevier.com/content/search/scopus", params={"query": "ISSN(00325910)", "count": 1}, headers=headers)
            entries = data.get("search-results", {}).get("entry", [])
            if entries:
                scopus_id = str(entries[0].get("dc:identifier", "")).replace("SCOPUS_ID:", "")
            self.stdout.write(json.dumps({"interface": "scopus_search", "status": "available", "records": len(entries)}))
        except SourceError as exc:
            self.stdout.write(json.dumps({"interface": "scopus_search", "status": exc.kind}))
        if scopus_id:
            try:
                abstract = fetch_scopus_abstract(client=client, scopus_id=scopus_id, api_key=settings.ELSEVIER_API_KEY, inst_token=settings.ELSEVIER_INST_TOKEN)
                self.stdout.write(json.dumps({"interface": "scopus_abstract", "status": "available" if abstract else "empty"}))
            except SourceError as exc:
                self.stdout.write(json.dumps({"interface": "scopus_abstract", "status": exc.kind}))
        else:
            self.stdout.write(json.dumps({"interface": "scopus_abstract", "status": "not_tested_no_identifier"}))
        doi = normalize_doi(options["doi"])
        if not doi:
            self.stdout.write(json.dumps({"interface": "article_fulltext", "status": "invalid_doi"}))
            return
        try:
            payload = client.get_bytes("https://api.elsevier.com/content/article/doi/" + quote(doi, safe="/"), params={"view": "FULL"}, headers={**headers, "Accept": "text/xml"})
            root = ElementTree.fromstring(payload)
            original = [node for node in root.iter() if node.tag.split("}")[-1] == "originalText"]
            text_chars = sum(len(" ".join(node.itertext()).strip()) for node in original)
            self.stdout.write(json.dumps({"interface": "article_fulltext", "status": "body_returned_unverified" if text_chars >= 3000 else "metadata_or_preview", "body_chars": text_chars}))
        except SourceError as exc:
            self.stdout.write(json.dumps({"interface": "article_fulltext", "status": exc.kind}))
        except Exception:
            self.stdout.write(json.dumps({"interface": "article_fulltext", "status": "parse_error"}))
