from datetime import timedelta
import json
from django.core.management.base import BaseCommand
from django.utils import timezone
from digest.models import PaperFeedback, Report

class Command(BaseCommand):
    help = "计算过去14天人工标注完整的日报前5相关率；缺失标签不计为已达标。"
    def handle(self, *args, **options):
        judged, relevant, incomplete, eligible = 0, 0, 0, 0
        for report in Report.objects.filter(kind=Report.Kind.DAILY, period_key__startswith="daily:", generated_at__gte=timezone.now()-timedelta(days=14)):
            ids = list(report.items.order_by("position").values_list("paper_id", flat=True)[:5])
            labels = dict(PaperFeedback.objects.filter(owner=report.owner, paper_id__in=ids).values_list("paper_id", "judgment"))
            if len(ids) < 5 or len(labels) < 5:
                incomplete += 1
                continue
            eligible += 1
            judged += len(ids)
            relevant += sum(labels[pk] in {"relevant", "follow"} for pk in ids)
        self.stdout.write(json.dumps({"fully_labeled_reports": eligible, "incomplete_reports": incomplete, "judged": judged,
            "precision_at_5": relevant/judged if judged else None, "target": 0.7,
            "target_met": relevant/judged >= 0.7 if judged else None}, ensure_ascii=False))
