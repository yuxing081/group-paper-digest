from django.conf import settings
from django.utils import timezone

def app_context(request):
    return {"app_name": "研读", "app_kicker": "LAB PAPERS", "digest_public_url": settings.DIGEST_PUBLIC_URL, "now": timezone.localtime(), "digest_send_mode": settings.DIGEST_SEND_MODE}
