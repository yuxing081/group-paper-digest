import json
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.conf import settings
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from .forms import ReportItemForm, ResearchProfileForm, SubscriptionForm
from .models import Delivery, Journal, Paper, PaperFeedback, PaperReceipt, Report, ReportItem, ResearchProfile, RunLog, Subscription

def _is_staff(request):
    return request.user.is_staff or request.user.is_superuser

def _visible_report_queryset(user):
    daily = Report.objects.filter(kind=Report.Kind.DAILY, owner=user)
    briefs = Report.objects.filter(kind=Report.Kind.BRIEFING).filter(status=Report.Status.PUBLISHED)
    if user.is_staff or user.is_superuser:
        briefs = Report.objects.filter(kind=Report.Kind.BRIEFING)
    return (daily | briefs).distinct().select_related("owner", "reviewed_by")

@login_required
def dashboard(request):
    profile, _ = ResearchProfile.objects.get_or_create(owner=request.user)
    subscriptions = Subscription.objects.filter(owner=request.user)
    latest_daily = Report.objects.filter(owner=request.user, kind=Report.Kind.DAILY).first()
    latest_briefing = Report.objects.filter(kind=Report.Kind.BRIEFING, status=Report.Status.PUBLISHED).first()
    return render(request, "digest/dashboard.html", {"profile": profile, "subscriptions": subscriptions, "latest_daily": latest_daily, "latest_briefing": latest_briefing, "stats": {"papers": Paper.objects.count(), "active_subscriptions": subscriptions.filter(enabled=True).count(), "reports": _visible_report_queryset(request.user).count()}})

@login_required
def subscription_list(request):
    return render(request, "digest/subscription_list.html", {"subscriptions": Subscription.objects.filter(owner=request.user).prefetch_related("journals")})

@login_required
@require_http_methods(["GET", "POST"])
def subscription_create(request):
    form = SubscriptionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        subscription = form.save(commit=False)
        subscription.owner = request.user
        subscription.save()
        form.save_m2m()
        messages.success(request, "订阅已保存。")
        return redirect("subscription_list")
    return render(request, "digest/subscription_form.html", {"form": form, "page_title": "新增订阅"})

@login_required
@require_http_methods(["GET", "POST"])
def subscription_update(request, pk):
    subscription = get_object_or_404(Subscription, pk=pk, owner=request.user)
    form = SubscriptionForm(request.POST or None, instance=subscription)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "订阅已更新。")
        return redirect("subscription_list")
    return render(request, "digest/subscription_form.html", {"form": form, "page_title": "编辑订阅", "subscription": subscription})

@login_required
@require_POST
def subscription_toggle(request, pk):
    subscription = get_object_or_404(Subscription, pk=pk, owner=request.user)
    subscription.enabled = not subscription.enabled
    subscription.save(update_fields=["enabled", "updated_at"])
    messages.success(request, "订阅已" + ("启用。" if subscription.enabled else "暂停。"))
    return redirect("subscription_list")

@login_required
@require_POST
def subscription_delete(request, pk):
    subscription = get_object_or_404(Subscription, pk=pk, owner=request.user)
    subscription.delete()
    messages.success(request, "订阅已删除。")
    return redirect("subscription_list")

@login_required
@require_http_methods(["GET", "POST"])
def profile_edit(request):
    profile, _ = ResearchProfile.objects.get_or_create(owner=request.user)
    form = ResearchProfileForm(request.POST or None, instance=profile)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "研究画像已保存。")
        return redirect("profile_edit")
    return render(request, "digest/profile_form.html", {"form": form, "profile": profile})

@login_required
def paper_list(request):
    query = " ".join(request.GET.get("q", "").split())
    papers = Paper.objects.select_related("journal")
    if query:
        papers = papers.filter(title__icontains=query) | papers.filter(abstract__icontains=query) | papers.filter(journal_name__icontains=query)
    paginator = Paginator(papers.distinct(), 20)
    page = paginator.get_page(request.GET.get("page"))
    return render(request, "digest/paper_list.html", {"page_obj": page, "query": query})

@login_required
def paper_detail(request, pk):
    paper = get_object_or_404(Paper.objects.select_related("journal"), pk=pk)
    feedback = PaperFeedback.objects.filter(owner=request.user, paper=paper).first()
    return render(request, "digest/paper_detail.html", {"paper": paper, "feedback": feedback})

@login_required
@require_POST
def paper_feedback(request, pk):
    paper = get_object_or_404(Paper, pk=pk)
    judgment = request.POST.get("judgment", "")
    if judgment not in {"relevant", "irrelevant", "follow"}:
        messages.error(request, "反馈选项无效。")
    else:
        PaperFeedback.objects.update_or_create(owner=request.user, paper=paper, defaults={"judgment": judgment, "note": request.POST.get("note", "")[:2000]})
        messages.success(request, "反馈已记录。")
    return redirect("paper_detail", pk=pk)

@login_required
def report_list(request):
    reports = _visible_report_queryset(request.user)
    return render(request, "digest/report_list.html", {"reports": reports})

@login_required
def report_detail(request, pk):
    report = get_object_or_404(Report.objects.select_related("owner", "reviewed_by").prefetch_related("items__paper"), pk=pk)
    if report.kind == Report.Kind.DAILY and report.owner_id != request.user.pk:
        raise Http404
    if report.kind == Report.Kind.BRIEFING and report.status != Report.Status.PUBLISHED and not _is_staff(request):
        raise Http404
    return render(request, "digest/report_detail.html", {"report": report, "can_review": _is_staff(request) and report.kind == Report.Kind.BRIEFING and report.status == Report.Status.DRAFT})

@login_required
def report_download(request, pk):
    report = get_object_or_404(Report, pk=pk)
    if report.kind == Report.Kind.DAILY and report.owner_id != request.user.pk:
        raise Http404
    if report.kind == Report.Kind.BRIEFING and report.status != Report.Status.PUBLISHED and not _is_staff(request):
        raise Http404
    try:
        from .reporting import render_report
        markdown_text = render_report(report=report)
    except Exception:
        messages.error(request, "报告当前无法渲染，请稍后重试。")
        return redirect("report_detail", pk=report.pk)
    response = HttpResponse(markdown_text, content_type="text/markdown; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{quote(report.period_key)}.md"'
    return response

@login_required
@require_http_methods(["GET", "POST"])
def report_item_edit(request, report_pk, item_pk):
    report = get_object_or_404(Report, pk=report_pk, kind=Report.Kind.BRIEFING, status=Report.Status.DRAFT)
    if not _is_staff(request):
        raise Http404
    item = get_object_or_404(ReportItem.objects.select_related("paper"), pk=item_pk, report=report)
    form = ReportItemForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        form.save()
        report.version += 1
        try:
            from .reporting import render_report
            report.markdown_text = render_report(report=report)
        except Exception:
            messages.error(request, "方法卡已保存，但报告渲染失败；请修复后再发布。")
        report.save(update_fields=["version", "markdown_text"])
        messages.success(request, "方法卡已保存。")
        return redirect("report_detail", pk=report.pk)
    return render(request, "digest/report_item_form.html", {"form": form, "report": report, "item": item})

@login_required
@require_POST
def report_publish(request, pk):
    report = get_object_or_404(Report, pk=pk, kind=Report.Kind.BRIEFING, status=Report.Status.DRAFT)
    if not _is_staff(request):
        raise Http404
    if not report.items.exists():
        messages.error(request, "空报告不能发布。")
        return redirect("report_detail", pk=pk)
    for item in report.items.select_related("paper"):
        try:
            from .analysis import validate_card_for_paper
            validate_card_for_paper(item.paper, item.method_card or {})
        except (ImportError, ValueError) as exc:
            messages.error(request, f"发布前校验未通过：{exc}")
            return redirect("report_detail", pk=pk)
    try:
        from .services import publish_briefing
        publish_briefing(report=report, reviewer=request.user)
    except Exception:
        messages.error(request, "简报发布未完成，请检查方法卡和运行状态。")
        return redirect("report_detail", pk=pk)
    messages.success(request, "双周简报已发布。")
    return redirect("report_detail", pk=pk)

@login_required
def delivery_list(request):
    deliveries = Delivery.objects.filter(owner=request.user).select_related("report")
    preview_dir = Path(settings.DIGEST_STATE_DIR) / "mail"
    for delivery in deliveries:
        delivery.preview_available = delivery.status == Delivery.Status.PREVIEW and (preview_dir / f"delivery-{delivery.pk}.eml").is_file()
    return render(request, "digest/delivery_list.html", {"deliveries": deliveries})

@login_required
def delivery_preview(request, pk):
    delivery = get_object_or_404(Delivery, pk=pk, owner=request.user, status=Delivery.Status.PREVIEW)
    preview_path = Path(settings.DIGEST_STATE_DIR) / "mail" / f"delivery-{delivery.pk}.eml"
    if not preview_path.is_file():
        raise Http404
    response = HttpResponse(preview_path.read_bytes(), content_type="message/rfc822")
    response["Content-Disposition"] = f'attachment; filename="delivery-{delivery.pk}.eml"'
    return response

@login_required
@require_POST
def delivery_retry(request, pk):
    delivery = get_object_or_404(Delivery, pk=pk, owner=request.user)
    if delivery.status != Delivery.Status.FAILED:
        messages.error(request, "只有明确失败的记录可以重试；预览和投递状态不确定的记录禁止自动重发。")
        return redirect("delivery_list")
    try:
        from .delivery import retry_delivery
        retry_delivery(delivery=delivery)
        messages.success(request, "已提交重试。")
    except Exception:
        messages.error(request, "重试未执行，请检查邮件服务配置和投递状态。")
    return redirect("delivery_list")

@login_required
def run_list(request):
    if not _is_staff(request):
        raise Http404
    return render(request, "digest/run_list.html", {"runs": RunLog.objects.all()[:100]})
