"""Full text is verified from identity AND body coverage, never from filenames."""
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
import hashlib
import re
import tempfile
from urllib.parse import quote
from defusedxml import ElementTree
from pypdf import PdfReader
from django.conf import settings
from .domain import SourceError, clean_text, normalize_doi
from .models import Paper, RunLog
from .ingestion import make_client

@dataclass
class FulltextResult:
    status: str
    text: str = ""
    evidence: list = field(default_factory=list)
    identity: dict = field(default_factory=dict)
    error_kind: str = ""
    file_path: str = ""

def _title_key(text):
    return "".join(c for c in str(text).casefold() if c.isalnum())

def _name(node):
    return node.tag.split("}")[-1].lower()

def _extract_dois(text):
    return list(dict.fromkeys(normalize_doi(value.rstrip(").,;]")) for value in re.findall(r"10\.\d{4,9}/[^\s<>]+", text) if normalize_doi(value.rstrip(").,;]"))))

def inspect_xml(content, *, expected_doi, expected_title):
    try:
        root = ElementTree.fromstring(content)
    except Exception:
        return FulltextResult(Paper.FulltextStatus.FAILED, error_kind="parse_error")
    cores = [node for node in root.iter() if _name(node) == "coredata"]
    core = cores[0] if cores else root
    titles = [clean_text(" ".join(node.itertext())) for node in core.iter() if _name(node) == "title"]
    dois = [normalize_doi(node.text) for node in core.iter() if _name(node) == "doi"]
    identity = {"returned_dois": dois, "returned_title": titles[0] if titles else "", "format": "xml"}
    if expected_doi and any(value and value != normalize_doi(expected_doi) for value in dois):
        return FulltextResult(Paper.FulltextStatus.MISMATCH, identity=identity)
    if titles and _title_key(expected_title) != _title_key(titles[0]):
        return FulltextResult(Paper.FulltextStatus.MISMATCH, identity=identity)
    originals = [node for node in root.iter() if _name(node) == "originaltext"]
    if not originals:
        return FulltextResult(Paper.FulltextStatus.ABSTRACT, identity=identity)
    original = originals[0]
    sections = []
    # Choose sections containing paragraphs directly; do not duplicate ancestor text.
    for node in original.iter():
        if _name(node) in {"section", "sec"}:
            paragraphs = [child for child in node if _name(child) in {"para", "p"}]
            if paragraphs:
                heading = next((clean_text(" ".join(c.itertext())) for c in node if _name(c) in {"section-title", "title"}), "正文")
                text = "\n".join(clean_text(" ".join(c.itertext())) for c in paragraphs)
                sections.append({"source_id": f"section-{len(sections)+1}", "locator": heading, "text": text})
    text = "\n\n".join(item["text"] for item in sections)
    substantial = len(text) >= 3000 and len(sections) >= 2
    identified = normalize_doi(expected_doi) in dois and bool(titles) and _title_key(expected_title) == _title_key(titles[0])
    if not (substantial and identified):
        identity["coverage"] = "缺少身份字段、结构化正文或完整性证据"
        return FulltextResult(Paper.FulltextStatus.PREVIEW, identity=identity)
    identity.update({"sections": len(sections), "body_chars": len(text), "coverage": "structured_body"})
    return FulltextResult(Paper.FulltextStatus.VERIFIED, text=text, evidence=sections, identity=identity)

def parse_pdf_with_docling(path):
    try:
        from docling.document_converter import DocumentConverter
    except ImportError:
        raise SourceError("missing_docling", "请安装requirements-fulltext.lock中的PDF解析依赖") from None
    # Lazy construction avoids model loading or downloads during web startup.
    result = DocumentConverter().convert(str(path))
    return result.document.export_to_markdown()

def inspect_pdf(content, *, expected_doi, expected_title, parser=None):
    try:
        if not content.startswith(b"%PDF-"):
            raise ValueError()
        reader = PdfReader(BytesIO(content))
        if not reader.pages or len(reader.pages) > 300:
            raise ValueError()
        first = reader.pages[0].extract_text() or ""
        identity = {"format": "pdf", "pages": len(reader.pages), "returned_dois": _extract_dois(first)}
        expected = normalize_doi(expected_doi)
        title_match = bool(_title_key(expected_title)) and _title_key(expected_title) in _title_key(first[:7000])
        if (identity["returned_dois"] and expected not in identity["returned_dois"]) or (len(first) > 150 and not title_match):
            return FulltextResult(Paper.FulltextStatus.MISMATCH, identity=identity)
        if len(reader.pages) < 2 or not title_match or not expected or expected not in identity["returned_dois"]:
            return FulltextResult(Paper.FulltextStatus.PREVIEW, identity=identity)
        pages = [page.extract_text() or "" for page in reader.pages]
        body = "\n".join(pages)
        coverage = len(body) >= 5000 and any(re.search(r"\b(?:references|bibliography)\b", page, re.I) for page in pages[-3:])
        coverage = coverage and bool(re.search(r"\b(?:methods?|materials|experiments?|results?|discussion|theor(?:y|etical))\b", "\n".join(pages[1:]), re.I))
        if not coverage:
            return FulltextResult(Paper.FulltextStatus.PREVIEW, identity=identity)
        with tempfile.TemporaryDirectory(dir=settings.DIGEST_STATE_DIR) as temporary:
            path = Path(temporary) / "input.pdf"
            path.write_bytes(content)
            parsed = (parser or parse_pdf_with_docling)(path)
        if not isinstance(parsed, str) or len(parsed) < 3000:
            return FulltextResult(Paper.FulltextStatus.PREVIEW, identity=identity)
        evidence = [{"source_id": f"page-{i}", "locator": f"PDF 第{i}页", "text": text} for i, text in enumerate(pages, 1) if text.strip()]
        identity.update({"coverage": "body_and_references", "body_chars": len(parsed), "parser": "docling"})
        return FulltextResult(Paper.FulltextStatus.VERIFIED, text=parsed, evidence=evidence, identity=identity)
    except SourceError as exc:
        return FulltextResult(Paper.FulltextStatus.PREVIEW, error_kind=exc.kind)
    except Exception:
        return FulltextResult(Paper.FulltextStatus.FAILED, error_kind="pdf_parse_error")

def fetch_fulltext(paper, *, client=None):
    client = client or make_client()
    if paper.fulltext_status == Paper.FulltextStatus.VERIFIED:
        return FulltextResult(paper.fulltext_status, paper.fulltext, paper.evidence, paper.fulltext_identity, file_path=paper.fulltext_path)
    if not paper.doi:
        return FulltextResult(Paper.FulltextStatus.ABSTRACT if paper.abstract else Paper.FulltextStatus.METADATA, error_kind="missing_doi")
    log = RunLog.objects.create(operation="fulltext", source="article_api_or_oa")
    before = getattr(client, "requests_count", 0)
    result = FulltextResult(Paper.FulltextStatus.FAILED, error_kind="no_fulltext_route")
    try:
        if settings.ELSEVIER_API_KEY:
            headers = {"X-ELS-APIKey": settings.ELSEVIER_API_KEY, "Accept": "text/xml"}
            if settings.ELSEVIER_INST_TOKEN:
                headers["X-ELS-Insttoken"] = settings.ELSEVIER_INST_TOKEN
            try:
                content = client.get_bytes("https://api.elsevier.com/content/article/doi/" + quote(paper.doi, safe="/"), params={"view": "FULL"}, headers=headers)
                result = inspect_xml(content, expected_doi=paper.doi, expected_title=paper.title)
            except SourceError as exc:
                result = FulltextResult(Paper.FulltextStatus.FAILED, error_kind=exc.kind)
        if result.status not in {Paper.FulltextStatus.VERIFIED, Paper.FulltextStatus.MISMATCH} and settings.UNPAYWALL_EMAIL:
            try:
                data = client.get_json("https://api.unpaywall.org/v2/" + quote(paper.doi, safe="/"), params={"email": settings.UNPAYWALL_EMAIL})
                location = data.get("best_oa_location") or {}
                pdf_url = location.get("url_for_pdf")
                if pdf_url:
                    content = client.get_bytes(pdf_url, max_bytes=20_000_000)
                    result = inspect_pdf(content, expected_doi=paper.doi, expected_title=paper.title)
                    if result.status == Paper.FulltextStatus.VERIFIED:
                        directory = settings.DIGEST_STATE_DIR / "fulltext"
                        directory.mkdir(parents=True, exist_ok=True)
                        path = directory / (hashlib.sha256(paper.doi.encode()).hexdigest() + ".pdf")
                        path.write_bytes(content)
                        result.file_path = str(path.relative_to(settings.DIGEST_STATE_DIR))
            except SourceError as exc:
                result.error_kind = exc.kind
        paper.fulltext_status, paper.fulltext_identity = result.status, {**result.identity, "error_kind": result.error_kind}
        paper.fulltext, paper.evidence, paper.fulltext_path = result.text, result.evidence, result.file_path
        paper.save(update_fields=["fulltext_status", "fulltext_identity", "fulltext", "evidence", "fulltext_path"])
        log.status = "success" if result.status == Paper.FulltextStatus.VERIFIED else result.status
        log.error_kind = result.error_kind
        return result
    finally:
        from django.utils import timezone
        log.counts = {"requests": getattr(client, "requests_count", 0)-before}
        log.finished_at = timezone.now()
        log.save()
