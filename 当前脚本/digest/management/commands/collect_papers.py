import json
from django.core.management.base import BaseCommand, CommandError
from digest.ingestion import collect_papers
from digest.enrichment import enrich_missing_abstracts
from digest.locks import JobBusy, job_lock

class Command(BaseCommand):
    help = "增量采集个人订阅和顶刊白名单；部分失败不影响其他来源。"
    def handle(self, *args, **options):
        try:
            with job_lock("collect-all"):
                result = collect_papers()
                result["abstracts"] = enrich_missing_abstracts()
                self.stdout.write(json.dumps(result, ensure_ascii=False))
        except JobBusy:
            raise CommandError("采集任务已在运行") from None
