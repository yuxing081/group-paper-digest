"""Collect real papers for the four research areas; preview/export only."""
import json
import os
from datetime import datetime
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

project_dir = Path(__file__).resolve().parents[1]
stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M%S")
run_dir = project_dir / "var" / ("research-digest-" + stamp)
run_dir.mkdir(parents=True, exist_ok=False)
os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DIGEST_DATABASE=str(run_dir / "db.sqlite3"),
    DIGEST_STATE_DIR=str(run_dir), DIGEST_SEND_MODE="preview", DIGEST_PROVIDER_MAX_PAGES="5",
    DIGEST_REQUEST_DELAY="1.1", LLM_API_KEY="", LLM_BASE_URL="", LLM_MODEL="")
sys.path.insert(0, str(project_dir))
import django
django.setup()
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone
from digest.enrichment import enrich_missing_abstracts
from digest.ingestion import collect_papers
from digest.models import Journal, Paper, PaperReceipt, ResearchProfile, RunLog, SourceCheckpoint, Subscription, Delivery
from digest.reporting import render_email
from digest.services import send_daily

def save(name, value):
    (run_dir / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

directions = [
    {"name": "颗粒动力学", "issns": ["0032-5910", "0022-1120", "0009-2509"],
     "keywords": ["particle collision", "granular", "discrete element", "particle breakage"], "global_phrase": "particle collision"},
    {"name": "电化学腐蚀在线监测", "issns": ["0010-938X"],
     "keywords": ["corrosion monitoring", "electrochemical impedance", "electrochemical noise", "polarization resistance"], "global_phrase": "corrosion monitoring"},
    {"name": "固体颗粒热储能", "issns": ["0360-5442"],
     "keywords": ["solid particle", "packed bed", "particle receiver", "granular thermal"], "global_phrase": "particle thermal energy storage"},
    {"name": "导电耐火砖储能", "issns": ["0360-5442"],
     "keywords": ["conductive refractory", "electrically conductive", "Joule heating", "resistive heating", "firebrick", "refractory brick"], "global_phrase": "conductive refractory"},
]
call_command("migrate", verbosity=0, interactive=False)
call_command("seed_catalog", verbosity=0)
Journal.objects.filter(is_top=True).update(enabled=False)
user = get_user_model().objects.create_user(username="research-live", email="yuxing081@outlook.com")
ResearchProfile.objects.create(owner=user, daily_limit=12, briefing_enabled=False)
exclusions = ["corrigendum", "erratum", "correction to", "endometriosis", "ovarian", "surgical", "cognitive performance"]
for area in directions:
    sub = Subscription.objects.create(owner=user, name=area["name"] + " · 目标期刊", mode="combined",
        keywords=area["keywords"], excluded_keywords=exclusions, max_papers=2)
    sub.journals.set(Journal.objects.filter(issn__in=area["issns"]))
    Subscription.objects.create(owner=user, name=area["name"] + " · 跨期刊", mode="keywords",
        keywords=[area["global_phrase"]], excluded_keywords=exclusions, max_papers=1)
save("subscriptions.json", directions)
print(json.dumps({"stage": "configured", "run_dir": str(run_dir)}, ensure_ascii=False), flush=True)
collection = collect_papers()
save("collection.json", collection)
print(json.dumps({"stage": "collected", **collection}, ensure_ascii=False), flush=True)
enrichment = enrich_missing_abstracts(limit=20)
first = send_daily()
counts = (Delivery.objects.count(), PaperReceipt.objects.count())
repeat = send_daily()
assert counts == (Delivery.objects.count(), PaperReceipt.objects.count())
deliveries = list(Delivery.objects.select_related("report"))
assert all(d.recipient == "yuxing081@outlook.com" for d in deliveries)
envelopes = []
for delivery in deliveries:
    items = list(delivery.report.items.select_related("paper"))
    text, _ = render_email(report=delivery.report, items=items, include_abstracts=False)
    text = text.replace("请阅读下方原文摘要", "请通过原文链接阅读摘要")
    prefix = ("本期按颗粒动力学、电化学腐蚀在线监测、固体颗粒热储能、导电耐火砖储能四个方向真实采集并按规则筛选。\n"
        "未配置模型：本信提供原题、期刊、日期精度、DOI及匹配原因，不含生成式解读。原文摘要保留在本地报告。\n"
        "日期仅精确到月的候选会明确标注待核实；与近7天窗口重叠不等于已确认近7天发表。\n"
        "网页归档仅本机可访问。本信末端使用Outlook连接发送，后台SMTP仍为预览模式。\n\n")
    envelopes.append({"to": delivery.recipient, "subject": "【研究方向实测】" + delivery.report.title, "text_content": prefix + text})
save("mail_exports.json", envelopes)
verification = {"finished_at": timezone.now(), "collection": collection, "enrichment": enrichment,
    "papers": Paper.objects.count(), "abstracts": Paper.objects.exclude(abstract="").count(),
    "first_daily": first, "repeated_daily": repeat, "stable_delivery_receipt_counts": counts,
    "logs": list(RunLog.objects.values("operation", "source", "status", "error_kind", "counts")),
    "checkpoints": list(SourceCheckpoint.objects.values("source", "query_label", "error_kind", "last_success_at")),
    "selected": [{"doi": item.paper.doi, "title": item.paper.title, "date_label": item.paper.publication_label,
         "metadata": item.paper.metadata.get("publication_dates", {}), "reason": item.personal_reason}
        for delivery in deliveries for item in delivery.report.items.select_related("paper")],
    "model_called": False, "smtp_sent": False, "outlook_sent": False}
save("verification.json", verification)
print(json.dumps({"stage": "ready_for_review", "run_dir": str(run_dir), "papers": verification["papers"],
    "abstracts": verification["abstracts"], "selected": len(verification["selected"])}, ensure_ascii=False), flush=True)
