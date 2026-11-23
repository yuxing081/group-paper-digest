"""Durable outbox with conservative handling of ambiguous SMTP outcomes."""
from datetime import timedelta
from email.utils import make_msgid
import smtplib
import ssl
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from .locks import JobBusy, job_lock
from .models import Delivery, Paper, PaperReceipt, Report, ResearchProfile, RunLog
from .reporting import render_email

def prepare_delivery(*, report, user):
    delivery, _ = Delivery.objects.get_or_create(report=report, owner=user,
        defaults={"recipient": user.email, "message_id": make_msgid(domain="group-paper-digest.local")})
    return delivery

def _enabled(delivery):
    user = delivery.owner
    profile, _ = ResearchProfile.objects.get_or_create(owner=user)
    return user.is_active and bool(user.email) and (profile.daily_enabled if delivery.report.kind == Report.Kind.DAILY else profile.briefing_enabled)

def send_delivery(*, delivery, allow_preview_upgrade=False, now=None):
    now = now or timezone.now()
    with job_lock(f"mail-user:{delivery.owner_id}", minutes=15):
        delivery.refresh_from_db()
        if delivery.report.status != Report.Status.PUBLISHED:
            raise ValueError("草稿不能发送")
        if delivery.status in {Delivery.Status.SENT, Delivery.Status.SENDING, Delivery.Status.UNCERTAIN}:
            return delivery
        if delivery.status == Delivery.Status.PREVIEW and not (allow_preview_upgrade and settings.DIGEST_SEND_MODE == "smtp"):
            return delivery
        if delivery.attempts >= settings.DIGEST_MAX_ATTEMPTS or (delivery.next_retry_at and delivery.next_retry_at > now):
            return delivery
        # Restrict real SMTP delivery to explicitly authorized destinations.
        if settings.DIGEST_SEND_MODE == "smtp" and delivery.owner.email.strip().lower() not in settings.DIGEST_ALLOWED_RECIPIENTS:
            delivery.status, delivery.error_kind = Delivery.Status.SUPPRESSED, "recipient_not_allowed"
            delivery.save(update_fields=["status", "error_kind"])
            return delivery
        if not _enabled(delivery):
            delivery.status = Delivery.Status.SUPPRESSED
            delivery.save(update_fields=["status"])
            return delivery
        # Restrict the set BEFORE reserving DOI receipts, not merely during rendering.
        items = list(delivery.report.items.exclude(paper__fulltext_status=Paper.FulltextStatus.MISMATCH).select_related("paper"))[:min(delivery.report.email_limit, settings.DIGEST_DAILY_MAX_ITEMS) if delivery.report.kind == Report.Kind.DAILY else delivery.report.email_limit]
        if delivery.report.kind == Report.Kind.DAILY and settings.DIGEST_SEND_MODE == "smtp":
            if any(not item.paper.abstract or not item.summary.strip() or item.summary != item.paper.chinese_summary for item in items):
                delivery.status, delivery.error_kind = Delivery.Status.SUPPRESSED, "missing_verified_chinese_summary"
                delivery.save(update_fields=["status", "error_kind"])
                return delivery
        if settings.DIGEST_SEND_MODE == "smtp" and any(item.paper.metadata.get("is_demo") for item in items):
            delivery.status, delivery.error_kind = Delivery.Status.SUPPRESSED, "demo_real_send_blocked"
            delivery.save(update_fields=["status", "error_kind"])
            return delivery
        if delivery.report.kind == Report.Kind.DAILY:
            if delivery.report.owner_id != delivery.owner_id:
                raise ValueError("日报收件人不匹配")
            if settings.DIGEST_SEND_MODE == "smtp":
                reserved = []
                with transaction.atomic():
                    for item in items:
                        receipt, _ = PaperReceipt.objects.get_or_create(owner=delivery.owner, paper=item.paper, defaults={"delivery": delivery})
                        if receipt.delivery_id == delivery.pk:
                            reserved.append(item)
                items = reserved
            # A local preview does not claim a paper was sent.
        if not items:
            delivery.status, delivery.error_kind = Delivery.Status.SUPPRESSED, "no_new_papers"
            delivery.save(update_fields=["status", "error_kind"])
            return delivery
        text, rich = render_email(report=delivery.report, items=items)
        delivery.recipient = delivery.owner.email
        delivery.status, delivery.last_attempt_at = Delivery.Status.SENDING, now
        delivery.attempts += 1
        delivery.save(update_fields=["recipient", "status", "last_attempt_at", "attempts"])
        log = RunLog.objects.create(operation="delivery", source=settings.DIGEST_SEND_MODE)
        try:
            message = EmailMultiAlternatives(subject=delivery.report.title, body=text, from_email=settings.DEFAULT_FROM_EMAIL,
                to=[delivery.recipient], headers={"Message-ID": delivery.message_id})
            message.attach_alternative(rich, "text/html")
            if settings.DIGEST_SEND_MODE == "preview":
                directory = settings.DIGEST_STATE_DIR / "mail"
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"delivery-{delivery.pk}.eml"
                path.write_bytes(message.message().as_bytes())
                delivery.preview_path = str(path.relative_to(settings.DIGEST_STATE_DIR))
                delivery.status = Delivery.Status.PREVIEW
            else:
                if message.send(fail_silently=False) != 1:
                    raise smtplib.SMTPServerDisconnected("result unknown")
                delivery.status = Delivery.Status.SENT
            delivery.error_kind, delivery.next_retry_at = "", None
            log.status = delivery.status
        except (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, ssl.SSLError, ConnectionRefusedError, smtplib.SMTPConnectError) as exc:
            delivery.status = Delivery.Status.FAILED
            delivery.error_kind = "tls_error" if isinstance(exc, ssl.SSLError) else "smtp_rejected"
            delivery.next_retry_at = now + timedelta(minutes=5 * (2 ** (delivery.attempts - 1)))
            PaperReceipt.objects.filter(delivery=delivery).delete()
            log.status, log.error_kind = "failed", delivery.error_kind
        except (smtplib.SMTPException, OSError, TimeoutError):
            # SMTP may have accepted DATA even when the client lost the response.
            delivery.status, delivery.error_kind, delivery.next_retry_at = Delivery.Status.UNCERTAIN, "delivery_unknown", None
            log.status, log.error_kind = "uncertain", "delivery_unknown"
        except (ValueError, TypeError):
            delivery.status, delivery.error_kind = Delivery.Status.FAILED, "invalid_message"
            PaperReceipt.objects.filter(delivery=delivery).delete()
            log.status, log.error_kind = "failed", "invalid_message"
        finally:
            delivery.save()
            log.counts = {"attempts": delivery.attempts, "papers": len(items), "messages": 1 if delivery.status in {Delivery.Status.SENT, Delivery.Status.PREVIEW} else 0}
            log.finished_at = timezone.now()
            log.save()
        return delivery

def retry_delivery(*, delivery):
    if delivery.status != Delivery.Status.FAILED or delivery.attempts >= settings.DIGEST_MAX_ATTEMPTS:
        raise ValueError("该记录不允许自动重试")
    if delivery.next_retry_at and delivery.next_retry_at > timezone.now():
        raise ValueError("尚未到重试时间")
    return send_delivery(delivery=delivery)

def recover_stale_deliveries(*, now=None):
    now = now or timezone.now()
    return Delivery.objects.filter(status=Delivery.Status.SENDING, last_attempt_at__lt=now-timedelta(minutes=30)).update(
        status=Delivery.Status.UNCERTAIN, error_kind="process_interrupted", next_retry_at=None)
