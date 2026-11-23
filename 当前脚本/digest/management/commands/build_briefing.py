from django.core.management.base import BaseCommand, CommandError
from digest.locks import JobBusy
from digest.services import build_briefing

class Command(BaseCommand):
    help = "生成待复核的双周方法简报，不自动发布。"
    def add_arguments(self, parser):
        parser.add_argument("--due-only", action="store_true", help="仅在启用且到期时生成（默认行为）")
        parser.add_argument("--force", action="store_true", help="手动生成本日草稿，不要求计划已启用")
    def handle(self, *args, **options):
        try:
            report = build_briefing(force=options["force"])
            self.stdout.write(f"草稿ID：{report.pk}；入选：{report.items.count()}篇" if report else "计划未启用或尚未到期。")
        except JobBusy:
            raise CommandError("简报生成任务已在运行") from None
