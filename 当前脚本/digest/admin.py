from django.contrib import admin
from .models import BriefingSchedule, Delivery, Journal, Paper, PaperFeedback, Report, ResearchArea, ResearchProfile, RunLog, SourceCheckpoint, Subscription

admin.site.site_header = "研读 · 课题组管理"
admin.site.site_title = "研读管理"

@admin.register(Journal)
class JournalAdmin(admin.ModelAdmin):
    list_display = ["name", "issn", "enabled", "is_top"]
    list_filter = ["enabled", "is_top"]
    search_fields = ["name", "issn"]

@admin.register(ResearchArea)
class ResearchAreaAdmin(admin.ModelAdmin):
    list_display = ["name"]

@admin.register(ResearchProfile)
class ResearchProfileAdmin(admin.ModelAdmin):
    list_display = ["owner", "area", "daily_enabled", "briefing_enabled"]
    list_filter = ["area", "daily_enabled", "briefing_enabled"]

@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ["name", "owner", "mode", "enabled"]
    list_filter = ["mode", "enabled"]
    filter_horizontal = ["journals"]

class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False
    def has_change_permission(self, request, obj=None):
        return False
    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(Paper)
class PaperAdmin(ReadOnlyAdmin):
    list_display = ["title", "journal_name", "published_at", "fulltext_status"]
    list_filter = ["fulltext_status", "journal"]
    search_fields = ["title", "doi"]

@admin.register(Report)
class ReportAdmin(ReadOnlyAdmin):
    list_display = ["title", "kind", "owner", "status", "version"]
    list_filter = ["kind", "status"]

@admin.register(Delivery)
class DeliveryAdmin(ReadOnlyAdmin):
    list_display = ["report", "owner", "status", "attempts", "error_kind", "next_retry_at"]
    list_filter = ["status", "error_kind"]

@admin.register(RunLog)
class RunLogAdmin(ReadOnlyAdmin):
    list_display = ["operation", "source", "status", "error_kind", "input_tokens", "output_tokens", "started_at"]
    list_filter = ["operation", "status", "error_kind"]

admin.site.register(SourceCheckpoint, ReadOnlyAdmin)
admin.site.register(PaperFeedback, ReadOnlyAdmin)
admin.site.register(BriefingSchedule)
