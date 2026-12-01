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
import sys
from datetime import date, datetime, timedelta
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


def paper_date_window(now: datetime):
    from digest.publication_dates import publication_window

    oldest = now.date() - timedelta(days=6)
    return oldest, now.date(), publication_window


def candidate_records(*, user, now: datetime, ledger: dict) -> list[dict]:
    """Return fresh subscription matches plus recent unsent report items."""
    from django.utils import timezone
    from digest.matching import match_subscription
    from digest.models import Paper, Report, ReportItem

    blocked = set(ledger["sent_dois"]) | set(ledger["uncertain_dois"])
    oldest, today, publication_window = paper_date_window(now)
    records: dict[int, dict] = {}

    def add(paper, score: float, reason: str) -> None:
        if paper.metadata.get("is_demo") or paper.fulltext_status == Paper.FulltextStatus.MISMATCH:
            return
        if paper.doi and paper.doi.lower() in blocked:
            return
        current = records.get(paper.pk)
        if current is None:
            records[paper.pk] = {"paper": paper, "score": score, "reasons": [reason]}
        else:
            current["score"] = max(current["score"], score)
            if reason not in current["reasons"]:
                current["reasons"].append(reason)

    # Existing reports are a recovery source: a failed/never-started delivery
    # must remain eligible on the following day until the parent writes ledger.
    since = now - timedelta(days=7)
    old_items = ReportItem.objects.filter(
        report__owner=user,
        report__kind=Report.Kind.DAILY,
        report__period_end__gte=since,
        report__period_end__lte=timezone.now(),
    ).select_related("paper", "paper__journal")
    for item in old_items:
        add(item.paper, 100.0, item.personal_reason or "上一期日报候选，尚未记录为已发送")

    papers = Paper.objects.filter(first_seen_at__gte=since, first_seen_at__lte=timezone.now()).exclude(
        fulltext_status=Paper.FulltextStatus.MISMATCH,
    ).select_related("journal")
    for subscription in user.subscriptions.filter(enabled=True).prefetch_related("journals"):
        journals = list(subscription.journals.filter(enabled=True))
        journal_ids = {journal.pk for journal in journals}
        journal_issns = {issn for journal in journals for issn in [journal.issn, *journal.issn_aliases]}
        matches = []
        for paper in papers:
            if paper.metadata.get("is_demo") or (paper.doi and paper.doi.strip().lower() in blocked):
                continue
            accepted, score, reason = match_subscription(
                title=paper.title,
                abstract=paper.abstract,
                paper_issns=paper.issns,
                paper_journal_id=paper.journal_id,
                mode=subscription.mode,
                journal_ids=journal_ids,
                journal_issns=journal_issns,
                keywords=subscription.keywords,
                excluded_keywords=subscription.excluded_keywords,
            )
            if not accepted:
                continue
            in_window, date_note = publication_window(
                published_at=paper.published_at,
                metadata=paper.metadata,
                since=oldest,
                until=today,
            )
            if not in_window:
                continue
            reason = f"{subscription.name}：{reason}"
            if date_note:
                reason += "；" + date_note
            matches.append((paper, score, reason))
        matches.sort(key=lambda item: (item[1], item[0].published_at or date.min, item[0].pk), reverse=True)
        for paper, score, reason in matches[: subscription.max_papers]:
            add(paper, score, reason)
    return sorted(records.values(), key=lambda item: (bool(item["paper"].abstract), item["score"], item["paper"].first_seen_at), reverse=True)


def paper_payload(record: dict) -> dict:
    paper = record["paper"]
    status = paper.fulltext_status
    evidence = "abstract" if paper.abstract else "metadata"
    return {
        "doi": paper.doi or "",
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


def balanced_records(records: list[dict], limit: int = DAILY_CAP) -> list[dict]:
    """Take a DOI-unique, direction-round-robin shortlist.

    The existing score remains the ordering within each direction, while the
    rotation prevents a high-volume area from consuming the whole packet.
    """
    buckets = {area["name"]: [] for area in directions}
    other = []
    for record in records:
        names = [
            area["name"]
            for area in directions
            if any(area["name"] in reason for reason in record["reasons"])
        ]
        if names:
            buckets[names[0]].append(record)
        else:
            other.append(record)
    names_in_order = list(buckets)
    start = int(os.environ.get("DIGEST_DIRECTION_START", "0")) % len(names_in_order)
    names_in_order = names_in_order[start:] + names_in_order[:start]
    selected, used = [], set()
    while len(selected) < limit:
        progressed = False
        for name in names_in_order:
            while buckets[name] and buckets[name][0]["paper"].pk in used:
                buckets[name].pop(0)
            if not buckets[name]:
                continue
            record = buckets[name].pop(0)
            paper_id = record["paper"].pk
            if paper_id in used:
                continue
            used.add(paper_id)
            selected.append(record)
            progressed = True
            if len(selected) >= limit:
                break
        if not progressed:
            break
    for record in other:
        if len(selected) >= limit:
            break
        if record["paper"].pk not in used:
            selected.append(record)
            used.add(record["paper"].pk)
    return selected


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
    collection = {"offline": True, "created": 0, "updated": 0, "requests": 0}
    profile = user.research_profile
    paused = not user.is_active or not profile.daily_enabled
    if not args.offline_export and not paused:
        collection = collect_papers(now=now, allowed_providers=args.providers)

    records = [] if paused else balanced_records(candidate_records(user=user, now=now, ledger=ledger), limit=daily_cap)
    # Keep the abstract-enrichment budget separate from provider pagination.
    if not args.offline_export and not paused:
        attempts = 0
        for record in records[:daily_cap]:
            paper = record["paper"]
            if paper.abstract or not paper.doi or attempts >= 10:
                continue
            ensure_abstract(paper)
            attempts += 1
        records = balanced_records(candidate_records(user=user, now=now, ledger=ledger), limit=10)

    items, metadata_only = [], []
    for record in records:
        paper = record["paper"]
        payload = paper_payload(record)
        if paper.doi and paper.abstract:
            items.append(payload)
        else:
            metadata_only.append(payload)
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
