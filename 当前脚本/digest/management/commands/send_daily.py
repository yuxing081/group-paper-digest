import json
from django.core.management.base import BaseCommand, CommandError
from digest.delivery import recover_stale_deliveries
from digest.locks import JobBusy, job_lock
from digest.services import send_daily

class Command(BaseCommand):
    help = "生成个人日报并投递（默认仅本地预览）；重试确定失败的邮件。"
    def add_arguments(self, parser):
        parser.add_argument("--send-previews", action="store_true", help="切换SMTP后显式允许发送当前日报的本地预览")
    def handle(self, *args, **options):
        try:
            with job_lock("send-daily-all"):
                recover_stale_deliveries()
                self.stdout.write(json.dumps(send_daily(allow_preview_upgrade=options["send_previews"]), ensure_ascii=False))
        except JobBusy:
            raise CommandError("日报任务已在运行") from None
