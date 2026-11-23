from contextlib import contextmanager
from datetime import timedelta
import secrets
from django.db import IntegrityError, transaction
from django.utils import timezone
from .models import JobLock

class JobBusy(Exception):
    pass

@contextmanager
def job_lock(name, *, minutes=180):
    token = secrets.token_hex(16)
    now = timezone.now()
    try:
        with transaction.atomic():
            JobLock.objects.filter(name=name, expires_at__lt=now).delete()
            JobLock.objects.create(name=name, token=token, expires_at=now + timedelta(minutes=minutes))
    except IntegrityError:
        raise JobBusy("同名任务正在运行") from None
    try:
        yield
    finally:
        JobLock.objects.filter(name=name, token=token).delete()
