from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from .domain import normalize_doi, normalize_issn

def default_providers():
    return ["crossref", "rss", "openalex", "scopus"]

class Journal(models.Model):
    name = models.CharField("期刊名称", max_length=250)
    issn = models.CharField("主ISSN", max_length=9, unique=True)
    issn_aliases = models.JSONField("其他ISSN", default=list, blank=True)
    rss_url = models.URLField("RSS地址", blank=True, max_length=1000)
    providers = models.JSONField("数据源", default=default_providers)
    enabled = models.BooleanField("启用", default=True)
    is_top = models.BooleanField("方法简报白名单", default=False)
    class Meta:
        ordering = ["name"]
        verbose_name = "期刊"
        verbose_name_plural = "期刊目录"
    def __str__(self):
        return self.name
    def clean(self):
        super().clean()
        normalized = normalize_issn(self.issn)
        if not normalized or sum((10 if value == "X" else int(value)) * weight for value, weight in zip(normalized.replace("-", ""), range(8, 0, -1))) % 11:
            raise ValidationError({"issn": "请输入有效的8位ISSN（含校验位），例如0032-5910。"})
        if not isinstance(self.issn_aliases, list) or any(not isinstance(value, str) or not normalize_issn(value) for value in self.issn_aliases):
            raise ValidationError({"issn_aliases": "其他ISSN应为字符串数组。"})
        if not isinstance(self.providers, list) or any(value not in {"crossref", "rss", "openalex", "scopus"} for value in self.providers):
            raise ValidationError({"providers": "数据源应为crossref、rss、openalex、scopus组成的数组。"})
        if self.rss_url and not self.rss_url.startswith("https://"):
            raise ValidationError({"rss_url": "RSS采集只接受HTTPS地址。"})
    def save(self, *args, **kwargs):
        self.issn = normalize_issn(self.issn) or self.issn
        self.issn_aliases = list(dict.fromkeys(normalize_issn(v) for v in self.issn_aliases if normalize_issn(v)))
        super().save(*args, **kwargs)

class ResearchArea(models.Model):
    name = models.CharField("研究方向", max_length=120, unique=True)
    description = models.TextField("研究简介", blank=True)
    methods_equipment = models.TextField("已有方法与设备", blank=True)
    bottlenecks = models.TextField("当前瓶颈", blank=True)
    conditions = models.TextField("适用条件", blank=True)
    representative_papers = models.TextField("代表论文（每行一条DOI或链接）", blank=True)
    class Meta:
        verbose_name = "共享课题画像"
        verbose_name_plural = "共享课题画像"
    def __str__(self):
        return self.name

class ResearchProfile(models.Model):
    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="research_profile")
    area = models.ForeignKey(ResearchArea, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="研究方向")
    research_object = models.TextField("研究对象", blank=True)
    methods_equipment = models.TextField("已有方法与设备", blank=True)
    bottlenecks = models.TextField("当前瓶颈", blank=True)
    conditions = models.TextField("适用条件", blank=True)
    representative_papers = models.TextField("代表论文（建议5—10篇，每行一条）", blank=True)
    daily_enabled = models.BooleanField("接收每日邮件", default=True)
    briefing_enabled = models.BooleanField("接收双周简报", default=True)
    daily_limit = models.PositiveSmallIntegerField("邮件展示上限", default=10, validators=[MinValueValidator(1), MaxValueValidator(50)])
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        verbose_name = "个人研究画像"
        verbose_name_plural = "个人研究画像"
    def __str__(self):
        return f"{self.owner.get_username()} 的研究画像"

class Subscription(models.Model):
    class Mode(models.TextChoices):
        JOURNALS = "journals", "指定期刊全部新研究"
        KEYWORDS = "keywords", "跨期刊关键词"
        COMBINED = "combined", "指定期刊内关键词"
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="subscriptions")
    name = models.CharField("订阅名称", max_length=120)
    mode = models.CharField("订阅方式", max_length=16, choices=Mode.choices, default=Mode.COMBINED)
    journals = models.ManyToManyField(Journal, blank=True, verbose_name="期刊")
    keywords = models.JSONField("英文关键词组", default=list, blank=True)
    excluded_keywords = models.JSONField("排除词组", default=list, blank=True)
    max_papers = models.PositiveSmallIntegerField("每次入选上限", default=10, validators=[MinValueValidator(1), MaxValueValidator(100)])
    enabled = models.BooleanField("启用", default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        ordering = ["-created_at"]
        verbose_name = "个人订阅"
        verbose_name_plural = "个人订阅"
        constraints = [models.CheckConstraint(condition=models.Q(max_papers__gte=1, max_papers__lte=100), name="subscription_limit_range")]
    def __str__(self):
        return self.name

class Paper(models.Model):
    @property
    def publication_label(self):
        from .publication_dates import publication_label
        return publication_label(published_at=self.published_at, metadata=self.metadata)

    class FulltextStatus(models.TextChoices):
        METADATA = "metadata_only", "仅元数据"
        ABSTRACT = "abstract_only", "仅摘要"
        PREVIEW = "preview", "预览或完整性待核验"
        VERIFIED = "fulltext_verified", "已核验全文"
        MISMATCH = "identity_mismatch", "身份不匹配"
        FAILED = "fetch_failed", "获取失败"
    identity_key = models.CharField(max_length=320, unique=True)
    doi = models.CharField("DOI", max_length=255, unique=True, null=True, blank=True)
    title = models.TextField("英文原题")
    journal = models.ForeignKey(Journal, null=True, blank=True, on_delete=models.SET_NULL)
    journal_name = models.CharField("期刊", max_length=250, blank=True)
    issns = models.JSONField(default=list, blank=True)
    authors = models.JSONField(default=list, blank=True)
    published_at = models.DateField("发表日期", null=True, blank=True)
    first_seen_at = models.DateTimeField("首次发现", default=timezone.now, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    abstract = models.TextField("摘要", blank=True)
    url = models.URLField("原文链接", max_length=2000, blank=True)
    sources = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    article_type = models.CharField(max_length=60, default="journal-article")
    chinese_summary = models.TextField("中文简述", blank=True)
    summary_hash = models.CharField(max_length=64, blank=True)
    fulltext_status = models.CharField(max_length=32, choices=FulltextStatus.choices, default=FulltextStatus.METADATA)
    fulltext = models.TextField(blank=True)
    fulltext_path = models.CharField(max_length=500, blank=True)
    fulltext_identity = models.JSONField(default=dict, blank=True)
    evidence = models.JSONField(default=list, blank=True)
    class Meta:
        ordering = ["-first_seen_at", "-pk"]
        verbose_name = "论文"
        verbose_name_plural = "论文库"
    def __str__(self):
        return self.title
    def save(self, *args, **kwargs):
        self.doi = normalize_doi(self.doi) or None
        super().save(*args, **kwargs)

class SourceCheckpoint(models.Model):
    source = models.CharField(max_length=30)
    query_key = models.CharField(max_length=64)
    query_label = models.CharField(max_length=250, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    error_kind = models.CharField(max_length=40, blank=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "query_key"], name="unique_source_query")]
        verbose_name = "来源检查点"
        verbose_name_plural = "来源检查点"

class RunLog(models.Model):
    operation = models.CharField(max_length=40)
    source = models.CharField(max_length=40, blank=True)
    status = models.CharField(max_length=30, default="running")
    error_kind = models.CharField(max_length=40, blank=True)
    counts = models.JSONField(default=dict, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        ordering = ["-started_at"]
        verbose_name = "运行记录"
        verbose_name_plural = "运行记录"

class Report(models.Model):
    class Kind(models.TextChoices):
        DAILY = "daily", "个人日报"
        BRIEFING = "briefing", "双周方法简报"
    class Status(models.TextChoices):
        DRAFT = "draft", "待复核"
        PUBLISHED = "published", "已发布"
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="reports")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    period_key = models.CharField(max_length=100, unique=True)
    title = models.CharField(max_length=250)
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    generated_at = models.DateTimeField(default=timezone.now)
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    markdown_text = models.TextField(blank=True)
    email_limit = models.PositiveSmallIntegerField(default=10)
    notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="reviewed_reports")
    published_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        ordering = ["-generated_at"]
        verbose_name = "报告"
        verbose_name_plural = "报告归档"
    def __str__(self):
        return self.title

class ReportItem(models.Model):
    report = models.ForeignKey(Report, on_delete=models.CASCADE, related_name="items")
    paper = models.ForeignKey(Paper, on_delete=models.PROTECT, related_name="report_items")
    position = models.PositiveIntegerField(default=0)
    summary = models.TextField(blank=True)
    personal_reason = models.TextField(blank=True)
    method_card = models.JSONField(default=dict, blank=True)
    class Meta:
        ordering = ["position", "pk"]
        constraints = [models.UniqueConstraint(fields=["report", "paper"], name="unique_report_paper")]

class Delivery(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "待发送"
        SENDING = "sending", "正在发送"
        PREVIEW = "preview", "已生成本地预览"
        SENT = "sent", "已发送"
        FAILED = "failed", "发送失败"
        UNCERTAIN = "uncertain", "投递结果待人工确认"
        SUPPRESSED = "suppressed", "已暂停或没有收件地址"
    report = models.ForeignKey(Report, on_delete=models.CASCADE, related_name="deliveries")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="deliveries")
    recipient = models.EmailField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    message_id = models.CharField(max_length=250, unique=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    error_kind = models.CharField(max_length=50, blank=True)
    preview_path = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["report", "owner"], name="unique_report_recipient")]
        ordering = ["-created_at"]
        verbose_name = "邮件记录"
        verbose_name_plural = "邮件记录"

class PaperReceipt(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    paper = models.ForeignKey(Paper, on_delete=models.CASCADE)
    delivery = models.ForeignKey(Delivery, on_delete=models.CASCADE)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "paper"], name="unique_daily_receipt")]

class BriefingSchedule(models.Model):
    name = models.CharField(max_length=40, unique=True, default="default")
    enabled = models.BooleanField("启用双周生成", default=False)
    next_due_at = models.DateTimeField(default=timezone.now)
    last_generated_at = models.DateTimeField(null=True, blank=True)
    class Meta:
        verbose_name = "双周生成计划"
        verbose_name_plural = "双周生成计划"

class JobLock(models.Model):
    name = models.CharField(max_length=120, unique=True)
    token = models.CharField(max_length=64)
    expires_at = models.DateTimeField()

class PaperFeedback(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    paper = models.ForeignKey(Paper, on_delete=models.CASCADE, related_name="feedback")
    judgment = models.CharField("反馈", max_length=16, choices=[("relevant", "有用"), ("irrelevant", "无关"), ("follow", "继续追踪")])
    note = models.TextField("备注", blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "paper"], name="unique_paper_feedback")]
