from collections import defaultdict, deque
from datetime import timedelta
import re
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .analysis import explain_relevance, generate_method_card, model_configured, reference_context, summarize_paper, validate_card_for_paper
from .delivery import prepare_delivery, send_delivery
from .domain import SourceError
from .fulltext import fetch_fulltext
from .enrichment import ensure_abstract
from .locks import JobBusy, job_lock
from .matching import match_subscription
from .models import BriefingSchedule, Delivery, Paper, PaperReceipt, Report, ReportItem, ResearchArea, ResearchProfile, RunLog
from .reporting import persist_report
from .publication_dates import publication_window

def build_daily_report(*, user, now=None):
    now = now or timezone.now()
    profile, _ = ResearchProfile.objects.get_or_create(owner=user)
    if not user.is_active or not profile.daily_enabled:
        return None
    # Do not send placeholder text as a real Chinese digest.
    if settings.DIGEST_SEND_MODE == "smtp" and not model_configured():
        return None
    daily_limit = min(profile.daily_limit, settings.DIGEST_DAILY_MAX_ITEMS)
    day = timezone.localtime(now).date().isoformat()
    key = f"daily:{user.pk}:{day}"
    with job_lock(key):
        if report := Report.objects.filter(period_key=key).first():
            return report
        previous = Report.objects.filter(owner=user, kind=Report.Kind.DAILY, period_key__startswith="daily:").order_by("-period_end").first()
        since = previous.period_end if previous else now - timedelta(days=7)
        papers = list(Paper.objects.filter(first_seen_at__gt=since, first_seen_at__lte=now).exclude(
            fulltext_status=Paper.FulltextStatus.MISMATCH).select_related("journal"))
        received = set(PaperReceipt.objects.filter(owner=user).values_list("paper_id", flat=True))
        papers = [paper for paper in papers if paper.pk not in received and not paper.metadata.get("is_demo")]
        maximum_age = 7 if previous is None else settings.DIGEST_MAX_PUBLICATION_AGE_DAYS
        oldest = timezone.localtime(now).date() - timedelta(days=maximum_age)
        today = timezone.localtime(now).date()
        papers = [paper for paper in papers if publication_window(published_at=paper.published_at,
                  metadata=paper.metadata, since=oldest, until=today)[0]]
        selected = {}
        for subscription in user.subscriptions.filter(enabled=True).prefetch_related("journals"):
            journals = list(subscription.journals.filter(enabled=True))
            ids = {journal.pk for journal in journals}
            issns = {issn for journal in journals for issn in [journal.issn, *journal.issn_aliases]}
            matches = []
            for paper in papers:
                accepted, score, reason = match_subscription(title=paper.title, abstract=paper.abstract,
                    paper_issns=paper.issns, paper_journal_id=paper.journal_id, mode=subscription.mode,
                    journal_ids=ids, journal_issns=issns, keywords=subscription.keywords, excluded_keywords=subscription.excluded_keywords)
                if accepted:
                    date_note = publication_window(published_at=paper.published_at, metadata=paper.metadata,
                                                   since=oldest, until=today)[1]
                    matches.append((paper, score, f"{subscription.name}：{reason}" + ("；" + date_note if date_note else "")))
            matches.sort(key=lambda item: (item[1], item[0].published_at.isoformat() if item[0].published_at else "", item[0].pk), reverse=True)
            for paper, score, reason in matches[:subscription.max_papers]:
                if paper.pk not in selected:
                    selected[paper.pk] = [paper, score, [reason]]
                else:
                    selected[paper.pk][2].append(reason)
                    selected[paper.pk][1] = max(selected[paper.pk][1], score)
        if not selected:
            return None
        prepared = []
        for paper, score, reasons in sorted(selected.values(), key=lambda item: (item[1], item[0].pk), reverse=True):
            if len(prepared) >= daily_limit:
                break
            ensure_abstract(paper)
            if paper.fulltext_status == Paper.FulltextStatus.MISMATCH or not paper.abstract:
                continue
            try:
                summary = summarize_paper(paper)
            except SourceError:
                if settings.DIGEST_SEND_MODE == "smtp":
                    continue
                summary = "中文自动解读暂不可用，请核对原文摘要。"
            reason = "；".join(reasons)
            try:
                reason = explain_relevance(paper=paper, profile=profile, base_reason=reason)
            except SourceError:
                pass
            prepared.append((paper, summary, reason))
        if not prepared:
            return None
        with transaction.atomic():
            report = Report.objects.create(owner=user, kind=Report.Kind.DAILY, period_key=key,
                title=f"个人论文日报 · {day}", period_start=since, period_end=now,
                status=Report.Status.PUBLISHED, published_at=now, email_limit=daily_limit,
                notes=("首次启用：近7天初始化检索。" if previous is None else f"本期为自上期报告以来新发现的论文。延迟入库论文的发表日期最多回溯{maximum_age}天。") + "筛选依据为标题与可获得的摘要；仅月精度且日期区间与窗口重叠的候选另标待核实，不保证近7天发表。仅有年份的条目暂不自动推送。")
            ReportItem.objects.bulk_create([ReportItem(report=report, paper=paper, position=i, summary=summary, personal_reason=reason)
                for i, (paper, summary, reason) in enumerate(prepared, 1)])
        persist_report(report)
        return report

def send_daily(*, now=None, allow_preview_upgrade=False):
    now = now or timezone.now()
    results = defaultdict(int)
    for user in get_user_model().objects.filter(is_active=True).order_by("pk"):
        try:
            report = build_daily_report(user=user, now=now)
            if report:
                delivery = send_delivery(delivery=prepare_delivery(report=report, user=user), now=now, allow_preview_upgrade=allow_preview_upgrade)
                results[delivery.status] += 1
        except JobBusy:
            results["busy"] += 1
    # Recover persisted outbox work, including briefing recipients interrupted after publish.
    for delivery in Delivery.objects.filter(status__in=[Delivery.Status.PENDING, Delivery.Status.FAILED], report__status=Report.Status.PUBLISHED,
        attempts__lt=settings.DIGEST_MAX_ATTEMPTS).filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now)):
        try:
            result = send_delivery(delivery=delivery, now=now)
            results["retried_" + result.status] += 1
        except JobBusy:
            results["busy"] += 1
    return dict(results)

def _briefing_candidates(*, since, until):
    per_journal = defaultdict(list)
    clues = re.compile(r"\b(method|algorithm|device|sensor|imaging|framework|inverse|measurement|platform|design|model|learning)\b", re.I)
    for paper in Paper.objects.filter(journal__is_top=True, journal__enabled=True, first_seen_at__gte=since, first_seen_at__lte=until):
        if not publication_window(published_at=paper.published_at, metadata=paper.metadata,
                since=(until-timedelta(days=settings.DIGEST_MAX_PUBLICATION_AGE_DAYS)).date(), until=until.date())[0]:
            continue
        if not paper.metadata.get("is_demo") and paper.fulltext_status != Paper.FulltextStatus.MISMATCH:
            if paper.article_type in {"journal-article", "article", "research-article", ""}:
                per_journal[paper.journal_id].append(paper)
    queues = []
    for papers in per_journal.values():
        papers.sort(key=lambda paper: (len(clues.findall(paper.title + " " + paper.abstract)), paper.first_seen_at), reverse=True)
        queues.append(deque(papers[:4]))
    # Balanced shortlist prevents high-volume journals drowning out other sources.
    selected = []
    while queues and len(selected) < 44:
        next_queues = []
        for queue in queues:
            selected.append(queue.popleft())
            if queue:
                next_queues.append(queue)
        queues = next_queues
    return selected

def build_briefing(*, now=None, force=False):
    now = now or timezone.now()
    with job_lock("build-briefing"):
        schedule, _ = BriefingSchedule.objects.get_or_create(name="default")
        if not force and (not schedule.enabled or schedule.next_due_at > now):
            return None
        anchor = now if force else schedule.next_due_at
        key = "briefing:" + timezone.localtime(anchor).date().isoformat()
        existing = Report.objects.filter(period_key=key).first()
        if existing and (existing.status == Report.Status.PUBLISHED or existing.items.exists()):
            return existing
        since = now - timedelta(days=14)
        report, _ = Report.objects.get_or_create(period_key=key, defaults={"kind": Report.Kind.BRIEFING,
            "title": "双周方法简报 · " + timezone.localtime(now).date().isoformat(), "period_start": since, "period_end": now,
            "status": Report.Status.DRAFT, "email_limit": 8})
        if existing:
            report.period_start, report.period_end, report.generated_at = since, now, now
            report.title = "双周方法简报 · " + timezone.localtime(now).date().isoformat()
            report.version += 1
            report.save(update_fields=["period_start", "period_end", "generated_at", "title", "version"])
        if not model_configured():
            report.notes = "待配置解读模型。本期尚未生成方法卡，不能发布；配置后重新运行生成命令。"
            persist_report(report)
            report.save(update_fields=["notes"])
            return report
        areas = list(ResearchArea.objects.values("name", "description", "methods_equipment", "bottlenecks", "conditions", "representative_papers"))
        for area in areas:
            area["representative_papers"] = reference_context(area["representative_papers"])
        cards, failures = [], defaultdict(int)
        for paper in _briefing_candidates(since=since, until=now):
            if len(cards) >= 16:
                break
            try:
                fetch_fulltext(paper)
                if paper.fulltext_status == Paper.FulltextStatus.MISMATCH:
                    failures["identity_mismatch"] += 1
                    continue
                ensure_abstract(paper)
                if paper.fulltext_status == Paper.FulltextStatus.MISMATCH:
                    failures["identity_mismatch"] += 1
                    continue
                card = generate_method_card(paper, areas=areas)
                if card["method_score"] >= 2:
                    cards.append((paper, card))
            except SourceError as exc:
                failures[exc.kind] += 1
        cards.sort(key=lambda pair: pair[1]["method_score"], reverse=True)
        with transaction.atomic():
            report.items.all().delete()
            for index, (paper, card) in enumerate(cards[:8], 1):
                ReportItem.objects.create(report=report, paper=paper, position=index,
                    summary=card.get("problem", "") + " " + card["innovation"], method_card=card)
            report.notes = f"本期有{min(len(cards),8)}篇通过自动证据校验，目标5—8篇；不足时不凑数。阅读深度逐篇标注，迁移建议均为待验证设想，发布前需人工复核。"
            if failures:
                report.notes += " 部分候选未通过获取或校验，详情见运行记录。"
            report.save()
            if cards:
                schedule.last_generated_at = now
                schedule.next_due_at = now + timedelta(days=14)
                schedule.save()
        RunLog.objects.create(operation="briefing", status="draft" if cards else "empty", counts={"accepted": len(cards[:8]), "failures": dict(failures)}, finished_at=timezone.now())
        persist_report(report)
        return report

def publish_briefing(*, report, reviewer):
    if not reviewer.is_staff:
        raise ValueError("只有管理员可发布")
    with job_lock(f"publish:{report.pk}"):
        report.refresh_from_db()
        if report.kind != Report.Kind.BRIEFING or report.status != Report.Status.DRAFT:
            raise ValueError("该报告不能发布")
        items = list(report.items.select_related("paper"))
        if not items:
            raise ValueError("空简报不能发布")
        for item in items:
            validated = validate_card_for_paper(item.paper, item.method_card)
            if validated != item.method_card:
                item.method_card = validated
                item.save(update_fields=["method_card"])
        with transaction.atomic():
            report.status, report.reviewed_by, report.published_at = Report.Status.PUBLISHED, reviewer, timezone.now()
            report.save(update_fields=["status", "reviewed_by", "published_at"])
            deliveries = [prepare_delivery(report=report, user=user) for user in get_user_model().objects.filter(is_active=True)]
        persist_report(report)
        for delivery in deliveries:
            try:
                send_delivery(delivery=delivery)
            except JobBusy:
                continue
        return report
