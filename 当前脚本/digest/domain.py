"""Provider-neutral records. These functions never load credentials or write files."""
from dataclasses import dataclass, field
from datetime import date
import hashlib
import re
from urllib.parse import unquote, urlsplit

@dataclass
class PaperCandidate:
    title: str
    doi: str = ""
    journal_name: str = ""
    issns: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    published_at: date | None = None
    abstract: str = ""
    url: str = ""
    source: str = ""
    source_id: str = ""
    metadata: dict = field(default_factory=dict)
    article_type: str = "journal-article"

@dataclass
class FetchResult:
    papers: list[PaperCandidate] = field(default_factory=list)
    completed: bool = True
    requests_count: int = 0

class SourceError(Exception):
    """Only safe, fixed messages may cross the HTTP boundary."""
    def __init__(self, kind: str, message: str = "", *, status_code: int | None = None):
        self.kind = kind
        self.status_code = status_code
        super().__init__(message or kind)

def normalize_doi(value: str) -> str:
    value = unquote(str(value or "")).strip()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", "", value, flags=re.I)
    value = value.rstrip(".,; ").lower()
    return value if re.fullmatch(r"10\.\d{4,9}/\S+", value) else ""

def normalize_issn(value: str) -> str:
    value = re.sub(r"[^0-9Xx]", "", str(value or "")).upper()
    return f"{value[:4]}-{value[4:]}" if len(value) == 8 else ""

def identity_key(*, doi: str, title: str, journal_name: str = "") -> str:
    if doi := normalize_doi(doi):
        return f"doi:{doi}"
    normalized = re.sub(r"\W+", "", f"{title} {journal_name}".casefold())
    return "title:" + hashlib.sha256(normalized.encode()).hexdigest()

def clean_text(value: str) -> str:
    import html
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", " ", str(value or "")))).strip()

def safe_public_link(value: str) -> str:
    try:
        parts = urlsplit(str(value or ""))
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
            return ""
        if re.search(r"(?:api.?key|token|password|secret)=", parts.query, re.I):
            return ""
        return str(value)
    except ValueError:
        return ""
