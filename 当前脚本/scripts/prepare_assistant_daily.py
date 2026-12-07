"""Prepare a bounded paper packet for the daily Codex-assisted digest.

This entry point deliberately stops before interpretation and delivery.  The
heartbeat reads the resulting JSON, writes the Chinese explanation, and sends
mail through the approved Outlook connector.  A separate state database keeps
the assistant run isolated from the group's web application's database.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


project_dir = Path(__file__).resolve().parents[1]
default_state_dir = project_dir / "var" / "assistant-daily"
recipient = "yuxing081@outlook.com"
DAILY_CAP = 3  # First-stage personal digest: at most three papers per email
local_zone = ZoneInfo("Asia/Shanghai")

# Keep this catalogue local to this entry point.  Importing the older runner
# would create a run directory and configure a user as an import side effect.
directions = [
    {
        "name": "颗粒动力学",
        "issns": ["0032-5910", "0022-1120", "0009-2509"],
        "keywords": ["particle collision", "granular", "discrete element", "particle breakage"],
        "global_phrase": "particle collision",
    },
    {
        "name": "电化学腐蚀在线监测",
        "issns": ["0010-938X"],
        "keywords": ["corrosion monitoring", "electrochemical impedance", "electrochemical noise", "polarization resistance"],
        "global_phrase": "corrosion monitoring",
    },
    {
        "name": "固体颗粒热储能",
        "issns": ["0360-5442"],
        "keywords": ["solid particle", "packed bed", "particle receiver", "granular thermal"],
        "global_phrase": "particle thermal energy storage",
    },
    {
        "name": "导电耐火砖储能",
        "issns": ["0360-5442"],
        "keywords": ["conductive refractory", "electrically conductive", "Joule heating", "resistive heating", "firebrick", "refractory brick"],
        "global_phrase": "conductive refractory",
    },
]
exclusions = ["corrigendum", "erratum", "correction to", "endometriosis", "ovarian", "surgical", "cognitive performance"]


def configure_environment(state_dir: Path) -> None:
    """Pin the run to the private state directory before Django is loaded."""
    state_dir.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        DJANGO_SETTINGS_MODULE="config.settings",
        DIGEST_DATABASE=str(state_dir / "db.sqlite3"),
        DIGEST_STATE_DIR=str(state_dir),
        DIGEST_SEND_MODE="preview",
        DIGEST_PROVIDER_MAX_PAGES="3",
        DIGEST_REQUEST_DELAY="1.1",
        DIGEST_MAX_ABSTRACT_REQUESTS="10",
        LLM_API_KEY="",
        LLM_BASE_URL="",
        LLM_MODEL="",
    )
    if str(project_dir) not in sys.path:
        sys.path.insert(0, str(project_dir))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="准备每日论文助理解读数据包")
    parser.add_argument("--offline-export", action="store_true", help="跳过真实采集，仅导出当前私有库")
    parser.add_argument("--providers", nargs="+", choices=("crossref", "openalex"),
                        help="仅采集指定来源；不影响默认的本地工作流")
    return parser.parse_args(argv)


def local_now() -> datetime:
    return datetime.now(local_zone)


def ensure_django(state_dir: Path) -> None:
    configure_environment(state_dir)
    import django
    from django.apps import apps
    from django.core.management import call_command

    if not apps.ready:
        django.setup()
        call_command("migrate", verbosity=0, interactive=False)
        # The command has a human-facing success line even at verbosity 0;
        # keep the CLI contract to one machine-readable result line.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            call_command("seed_catalog", verbosity=0)


def ensure_account_and_subscriptions():
    """Create only missing defaults; an existing member configuration wins."""
    from django.contrib.auth import get_user_model
    from digest.models import Journal, ResearchProfile, Subscription

    user_model = get_user_model()
    user, created = user_model.objects.get_or_create(
        username="assistant-daily",
        defaults={"email": recipient, "is_active": True},
    )
    changed = []
    if user.email != recipient:
        user.email = recipient
        changed.append("email")
    if created or user.has_usable_password():
        user.set_unusable_password()
        changed.append("password")
    if changed:
        user.save(update_fields=sorted(set(changed)))
    ResearchProfile.objects.get_or_create(
        owner=user,
        defaults={"daily_enabled": True, "briefing_enabled": False, "daily_limit": DAILY_CAP},
    )

    for area in directions:
        name = area["name"] + " · 目标期刊"
        subscription, created = Subscription.objects.get_or_create(
            owner=user,
            name=name,
            defaults={
                "mode": Subscription.Mode.COMBINED,
                "keywords": area["keywords"],
                "excluded_keywords": exclusions,
                "max_papers": 10,
                "enabled": True,
            },
        )
        if created:
            subscription.journals.set(Journal.objects.filter(issn__in=area["issns"]))
        Subscription.objects.get_or_create(
            owner=user,
            name=area["name"] + " · 跨期刊",
            defaults={
                "mode": Subscription.Mode.KEYWORDS,
                "keywords": [area["global_phrase"]],
                "excluded_keywords": exclusions,
                "max_papers": 10,
                "enabled": True,
            },
        )
    return user


def configure_member(member):
    """Populate the isolated database with the requested subscription only."""
    from django.contrib.auth import get_user_model
    from digest.models import Journal, ResearchProfile, Subscription
    from digest.domain import normalize_issn

    user = get_user_model().objects.create(username="assistant-member", is_active=True)
    ResearchProfile.objects.create(owner=user, daily_enabled=True, briefing_enabled=False,
                                   daily_limit=member["max_papers"])
    catalogue = list(Journal.objects.all())
    journals = []
    for raw in member["journals"]:
        issn = normalize_issn(raw)
        found = [j for j in catalogue if j.name.casefold() == raw.casefold()
                 or (issn and issn in [j.issn, *j.issn_aliases])]
        if not found and issn:
            if sum((10 if ch == "X" else int(ch)) * weight
                   for ch, weight in zip(issn.replace("-", ""), range(8, 0, -1))) % 11:
                raise ValueError("invalid journal ISSN checksum")
            journal = Journal.objects.create(name=issn, issn=issn, providers=["crossref", "openalex"])
            catalogue.append(journal)
            found = [journal]
        if len(found) != 1:
            raise ValueError("unknown or ambiguous journal name; supply its ISSN")
        journals.extend(found)
    modes = ([Subscription.Mode.COMBINED] if member["match"] == "both" else
             ([Subscription.Mode.KEYWORDS] if member["keywords"] else []) +
             ([Subscription.Mode.JOURNALS] if journals else []))
    for mode in modes:
        sub = Subscription.objects.create(owner=user, name=mode.label, mode=mode,
            keywords=member["keywords"] if mode != Subscription.Mode.JOURNALS else [],
            excluded_keywords=member["exclude_keywords"], max_papers=10)
        if mode != Subscription.Mode.KEYWORDS:
            sub.journals.set(journals)
    return user


def read_ledger(state_dir: Path) -> dict:
    path = state_dir / "sent-ledger.json"
    if not path.exists():
        initial = {"sent_dois": [], "uncertain_dois": []}
        path.write_text(json.dumps(initial, ensure_ascii=False, indent=2), encoding="utf-8")
        return initial
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("sent-ledger.json 无法解析；为避免重复发送，已停止本次导出") from exc
    if not isinstance(data, dict):
        raise ValueError("sent-ledger.json 格式错误；为避免重复发送，已停止本次导出")
    values = {}
    for field in ("sent_dois", "uncertain_dois"):
        if field not in data:
            raise ValueError(f"sent-ledger.json 缺少 {field}；为避免重复发送，已停止本次导出")
        raw_values = data[field]
        if not isinstance(raw_values, list) or any(not isinstance(value, str) for value in raw_values):
            raise ValueError(f"sent-ledger.json 的 {field} 字段格式错误；为避免重复发送，已停止本次导出")
        values[field] = raw_values
    return {
        "sent_dois": sorted({value.strip().lower() for value in values["sent_dois"] if value.strip()}),
        "uncertain_dois": sorted({value.strip().lower() for value in values["uncertain_dois"] if value.strip()}),
    }


def lookback_start(day: date) -> date:
    """Five calendar years, clamping Feb 29 when the boundary is not a leap year."""
    try:
        return day.replace(year=day.year - 5)
    except ValueError:
        return day.replace(year=day.year - 5, day=28)


def dated_within(paper, oldest: date, today: date):
    """Accept partial dates only if the entire evidenced interval fits."""
    from calendar import monthrange
    from digest.publication_dates import effective_date, partial_evidence

    exact = effective_date(paper.published_at, paper.metadata)
    if exact:
        return oldest <= exact <= today, exact, ""
    evidence = partial_evidence(paper.metadata)
    precision = evidence.get("precision")
    try:
        if precision == "month":
            year, month = map(int, evidence["value"].split("-"))
            start = date(year, month, 1)
            end = date(year, month, monthrange(year, month)[1])
        elif precision == "year":
            year = int(evidence["value"])
            start, end = date(year, 1, 1), date(year, 12, 31)
        else:
            return False, date.min, ""
    except (TypeError, ValueError, KeyError):
        return False, date.min, ""
    return oldest <= start <= end <= today, start, "出版日期仅精确到" + ("月份" if precision == "month" else "年份")


def candidate_records(*, user, now: datetime, blocked_dois: set[str]) -> list[dict]:
    """Score only unseen papers against this subscription's title, abstract and journal criteria."""
    from digest.domain import normalize_doi
    from digest.matching import match_subscription
    from digest.models import Paper

    today = now.date()
    oldest = lookback_start(today)
    records: dict[int, dict] = {}
    subscriptions = []
    for sub in user.subscriptions.filter(enabled=True).prefetch_related("journals"):
        journals = list(sub.journals.filter(enabled=True))
        subscriptions.append((sub, {j.pk for j in journals}, {x for j in journals for x in [j.issn, *j.issn_aliases]}))

    papers = Paper.objects.exclude(fulltext_status=Paper.FulltextStatus.MISMATCH).select_related("journal")
    for paper in papers.iterator(chunk_size=250):
        if paper.metadata.get("is_demo"):
            continue
        doi = normalize_doi(paper.doi or "")
        if doi in blocked_dois or not re.fullmatch(r"10\.\d{4,9}/[^\s]+", doi):
            continue
        accepted_date, rank_date, date_note = dated_within(paper, oldest, today)
        if not accepted_date:
            continue
        for sub, journal_ids, journal_issns in subscriptions:
            accepted, score, reason = match_subscription(
                title=paper.title, abstract=paper.abstract, paper_issns=paper.issns,
                paper_journal_id=paper.journal_id, mode=sub.mode,
                journal_ids=journal_ids, journal_issns=journal_issns,
                keywords=sub.keywords, excluded_keywords=sub.excluded_keywords,
            )
            if not accepted:
                continue
            reason = f"{sub.name}：{reason}" + ("；" + date_note if date_note else "")
            record = records.setdefault(paper.pk, {"paper": paper, "doi": doi, "score": 0.0, "rank_date": rank_date, "reasons": []})
            record["score"] = max(record["score"], score)
            if reason not in record["reasons"]:
                record["reasons"].append(reason)
    return sorted(records.values(), key=lambda row: (-row["score"], -row["rank_date"].toordinal(), row["doi"]))


def shortlist(records: list[dict], blocked_dois: set[str], limit: int) -> list[dict]:
    """Take up to the cap from the unique, abstract-backed, unseen ranked rows."""
    cap = min(limit, DAILY_CAP)
    if cap <= 0:
        return []
    used = set(blocked_dois)
    selected = []
    for row in records:
        abstract = row["paper"].abstract
        if row["doi"] in used or not (abstract and abstract.strip()):
            continue
        used.add(row["doi"])
        selected.append(row)
        if len(selected) == cap:
            break
    return selected


def paper_payload(record: dict) -> dict:
    paper = record["paper"]
    status = paper.fulltext_status
    evidence = "abstract" if paper.abstract else "metadata"
    return {
        "doi": record["doi"],
        "title": paper.title,
        "journal": paper.journal_name or (paper.journal.name if paper.journal else ""),
        "publication_label": paper.publication_label,
        "published_at": paper.published_at.isoformat() if paper.published_at else "",
        "abstract": paper.abstract,
        "match_reason": "；".join(record["reasons"]),
        "evidence_level": evidence,
        "fulltext_status": status,
        "url": paper.url,
        "sources": list(paper.sources),
    }


def write_packet(*, state_dir: Path, now: datetime, items: list[dict], metadata_only: list[dict], ledger: dict, collection: dict, user) -> Path:
    packet_dir = state_dir / "packets"
    packet_dir.mkdir(parents=True, exist_ok=True)
    packet_path = (packet_dir / f"packet-{now.date().isoformat()}.json").resolve()
    packet = {
        "kind": "assistant_daily_packet",
        "date": now.date().isoformat(),
        "recipient": recipient,
        "status": "ready" if items else "empty",
        "model_required": True,
        "model_called": False,
        "send_ready": bool(items),
        "reading_policy": "仅依据每篇的英文摘要和证据字段进行中文解读；摘要缺失项不得生成中文摘要、算法步骤或实验结论。",
        "directions": [area["name"] for area in directions],
        "collection": collection,
        "items": items[:DAILY_CAP],
        "metadata_only": metadata_only,
        "ledger": ledger,
        "created_at": now.isoformat(),
    }
    packet_path.write_text(json.dumps(packet, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return packet_path


def run(argv: list[str] | None = None) -> dict:
    args = parse_args(argv)
    configured_state = os.environ.get("ASSISTANT_DAILY_STATE_DIR", "").strip()
    state_dir = Path(configured_state) if configured_state else default_state_dir
    if not state_dir.is_absolute():
        state_dir = (project_dir / state_dir).resolve()
    configure_environment(state_dir)
    ensure_django(state_dir)
    from django.apps import apps
    from digest.enrichment import ensure_abstract
    from digest.ingestion import collect_papers
    from digest.models import Journal, Paper

    supplied = os.environ.get("DIGEST_MEMBER_FILTER")
    member = json.loads(supplied) if supplied else None
    if member:
        Journal.objects.filter(is_top=True).update(is_top=False)
    else:
        Journal.objects.filter(is_top=True).update(enabled=False)
    user = configure_member(member) if member else ensure_account_and_subscriptions()
    daily_cap = member["max_papers"] if member else DAILY_CAP
    now = local_now()
    ledger = read_ledger(state_dir)
    blocked_dois = set(ledger["sent_dois"]) | set(ledger["uncertain_dois"])
    collection = {"offline": True, "created": 0, "updated": 0, "requests": 0}
    profile = user.research_profile
    paused = not user.is_active or not profile.daily_enabled
    if not args.offline_export and not paused:
        historical_since = datetime.combine(lookback_start(now.date()), datetime.min.time(), tzinfo=now.tzinfo)
        collection = collect_papers(now=now, allowed_providers=args.providers, historical_since=historical_since)

    records = [] if paused else candidate_records(user=user, now=now, blocked_dois=blocked_dois)
    # Enrich a bounded set of leading matches, then rescore on the available abstract.
    if not args.offline_export and not paused:
        missing_abstract = [r for r in records if not r["paper"].abstract]
        for record in missing_abstract[:10]:
            ensure_abstract(record["paper"])
        if missing_abstract:
            records = candidate_records(user=user, now=now, blocked_dois=blocked_dois)

    items = [paper_payload(row) for row in shortlist(records, blocked_dois, daily_cap)]
    metadata_only = [paper_payload(row) for row in records if not row["paper"].abstract][:10]
    packet_path = write_packet(
        state_dir=state_dir,
        now=now,
        items=items[:daily_cap],
        metadata_only=metadata_only,
        ledger=ledger,
        collection=collection,
        user=user,
    )
    result = {
        "packet_path": str(packet_path),
        "status": "ready" if items else "empty",
        "items": min(len(items), daily_cap),
        "metadata_only": len(metadata_only),
        "collection": collection,
        "recipient": recipient,
    }
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return result


def main(argv: list[str] | None = None) -> int:
    run(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
