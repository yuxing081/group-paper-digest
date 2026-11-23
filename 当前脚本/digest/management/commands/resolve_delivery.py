from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from digest.locks import job_lock
from digest.models import Delivery, RunLog

class Command(BaseCommand):
    help = "人工核对邮箱服务商后，解除不确定投递；本命令不发送邮件。"
    def add_arguments(self, parser):
        parser.add_argument("delivery_id", type=int)
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--accepted", action="store_true")
        group.add_argument("--not-accepted", action="store_true")
    def handle(self, *args, **options):
        try:
            delivery = Delivery.objects.get(pk=options["delivery_id"], status=Delivery.Status.UNCERTAIN)
        except Delivery.DoesNotExist:
            raise CommandError("未找到待人工确认的投递记录") from None
        with job_lock(f"mail-user:{delivery.owner_id}"):
            delivery.status = Delivery.Status.SENT if options["accepted"] else Delivery.Status.FAILED
            delivery.error_kind = "manual_accepted" if options["accepted"] else "manual_not_accepted"
            delivery.next_retry_at = None if options["accepted"] else timezone.now()
            if options["not_accepted"]:
                delivery.attempts = min(delivery.attempts, 2)
            delivery.save()
            RunLog.objects.create(operation="resolve_delivery", status=delivery.status, counts={"delivery_id": delivery.pk}, finished_at=timezone.now())
        self.stdout.write("已记录人工核对结果；本命令未发送邮件。")
