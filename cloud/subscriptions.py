"""Validate personal subscription files without Django or network access."""
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re

ID = re.compile(r"[a-z][a-z0-9-]{1,30}[a-z0-9]")
EMAIL = re.compile(r"[A-Za-z0-9_+.-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
FIELDS = {"email", "keywords", "journals", "exclude_keywords", "match", "max_papers", "email_enabled"}


@dataclass(frozen=True)
class Subscription:
    member: str
    email: str
    keywords: list[str]
    journals: list[str]
    exclude_keywords: list[str]
    match: str
    max_papers: int
    email_enabled: bool

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def parse_subscription(member, data):
    if not isinstance(member, str) or (not ID.fullmatch(member) or member == "all") or not isinstance(data, dict) or set(data) != FIELDS:
        raise ValueError("invalid member ID or fields")
    def phrases(field, maximum):
        value = data[field]
        if not isinstance(value, list) or len(value) > maximum or any(
                not isinstance(word, str) or not word.strip() or len(word.strip()) > 120
                or any(ord(c) < 32 for c in word) for word in value):
            raise ValueError(f"invalid {field}")
        return list({s.strip().casefold(): s.strip() for s in value}.values())
    keywords, journals = phrases("keywords", 6), phrases("journals", 5)
    match, limit, enabled, email = (data[k] for k in ("match", "max_papers", "email_enabled", "email"))
    if (not (keywords or journals) or match not in ("any", "both") or (match == "both" and not (keywords and journals))
            or type(limit) is not int or not 1 <= limit <= 3 or type(enabled) is not bool
            or not isinstance(email, str) or len(email) > 254 or not EMAIL.fullmatch(email)):
        raise ValueError("invalid match, paper limit, delivery switch, or email address")
    return Subscription(member, email.lower(), keywords, journals, phrases("exclude_keywords", 6), match, limit, enabled)


def load_subscriptions(directory: Path):
    paths = sorted(directory.glob("*.json"))
    if len(paths) > 8:
        raise ValueError("at most eight personal profiles per workflow")
    result = {}
    emails = set()
    for path in paths:
        try:
            if path.is_symlink() or path.stat().st_size > 8192:
                raise ValueError("invalid profile file")
            item = parse_subscription(path.stem, json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields))
            if item.email in emails:
                raise ValueError("duplicate delivery address")
            result[item.member] = item
            emails.add(item.email)
        except (OSError, ValueError) as exc:
            # Do not print private addresses or raw JSON.
            name = path.stem if ID.fullmatch(path.stem) else "(invalid filename)"
            raise ValueError(f"invalid member profile: {name}") from exc
    return result


def is_approved(item, config):
    mapping = json.loads(config or "{}", object_pairs_hook=unique_fields)
    if (not isinstance(mapping, dict) or any(not ID.fullmatch(k) or not isinstance(v, str)
            or not EMAIL.fullmatch(v) for k, v in mapping.items())):
        raise ValueError("invalid approved-recipient mapping")
    return item.email_enabled and mapping.get(item.member, "").lower() == item.email
