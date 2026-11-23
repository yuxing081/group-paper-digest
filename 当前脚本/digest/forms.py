from django import forms
from django.core.exceptions import ValidationError
from .models import Journal, ResearchProfile, Subscription
from .models import ReportItem
import json

def split_terms(value):
    terms = []
    for line in (value or "").replace(",", "\n").splitlines():
        term = " ".join(line.strip().split())
        if term and term.casefold() not in {item.casefold() for item in terms}:
            terms.append(term)
    return terms

class SubscriptionForm(forms.ModelForm):
    keywords_text = forms.CharField(label="关键词组", required=False, widget=forms.Textarea(attrs={"rows": 4, "placeholder": "每行一个英文词组，也可以用逗号分隔"}), help_text="默认匹配标题和可获得的摘要；关键词之间按任一命中处理。")
    excluded_keywords_text = forms.CharField(label="排除词组", required=False, widget=forms.Textarea(attrs={"rows": 3, "placeholder": "可选，每行一个排除词组"}))
    journals = forms.ModelMultipleChoiceField(label="期刊", queryset=Journal.objects.filter(enabled=True), required=False, widget=forms.CheckboxSelectMultiple)
    class Meta:
        model = Subscription
        fields = ["name", "mode", "journals", "keywords_text", "excluded_keywords_text", "max_papers", "enabled"]
        labels = {"name": "订阅名称", "mode": "订阅方式", "max_papers": "每次最多推送", "enabled": "启用此订阅"}
        widgets = {"name": forms.TextInput(attrs={"placeholder": "例如：颗粒碰撞与黏附"}), "mode": forms.RadioSelect, "max_papers": forms.NumberInput(attrs={"min": 1, "max": 100})}
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["keywords_text"].initial = "\n".join(self.instance.keywords or [])
            self.fields["excluded_keywords_text"].initial = "\n".join(self.instance.excluded_keywords or [])
    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("mode")
        journals = cleaned.get("journals")
        keywords = split_terms(cleaned.get("keywords_text"))
        excluded = split_terms(cleaned.get("excluded_keywords_text"))
        if len(keywords) > 20:
            self.add_error("keywords_text", "关键词组最多填写20个。")
        if any(len(term) > 120 for term in keywords + excluded):
            self.add_error("keywords_text", "每个关键词组最多120个字符。")
        if sum(len(term) for term in keywords + excluded) > 2000:
            self.add_error("keywords_text", "关键词总长度过大，请合并或删减。")
        if mode in {Subscription.Mode.JOURNALS, Subscription.Mode.COMBINED} and not journals:
            self.add_error("journals", "指定期刊模式至少选择一个启用期刊。")
        if mode in {Subscription.Mode.KEYWORDS, Subscription.Mode.COMBINED} and not keywords:
            self.add_error("keywords_text", "关键词模式至少填写一个英文词组。")
        cleaned["keywords"] = keywords
        cleaned["excluded_keywords"] = excluded
        return cleaned
    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.keywords = self.cleaned_data.get("keywords", [])
        instance.excluded_keywords = self.cleaned_data.get("excluded_keywords", [])
        if commit:
            instance.save()
            self.save_m2m()
        return instance

class ResearchProfileForm(forms.ModelForm):
    class Meta:
        model = ResearchProfile
        fields = ["area", "research_object", "methods_equipment", "bottlenecks", "conditions", "representative_papers", "daily_enabled", "briefing_enabled", "daily_limit"]
        labels = {"area": "研究方向", "research_object": "研究对象", "methods_equipment": "已有方法与设备", "bottlenecks": "当前瓶颈", "conditions": "适用条件", "representative_papers": "代表论文", "daily_enabled": "接收每日邮件", "briefing_enabled": "接收双周简报", "daily_limit": "每日邮件最多展示"}
        widgets = {"research_object": forms.Textarea(attrs={"rows": 4}), "methods_equipment": forms.Textarea(attrs={"rows": 4}), "bottlenecks": forms.Textarea(attrs={"rows": 4}), "conditions": forms.Textarea(attrs={"rows": 4}), "representative_papers": forms.Textarea(attrs={"rows": 5, "placeholder": "每行一条 DOI 或链接"}), "daily_limit": forms.NumberInput(attrs={"min": 1, "max": 50})}
    def clean_daily_limit(self):
        value = self.cleaned_data["daily_limit"]
        if not 1 <= value <= 50:
            raise ValidationError("每日展示数量必须在1—50之间。")
        return value

class ReportItemForm(forms.ModelForm):
    method_card_json = forms.CharField(label="方法卡 JSON", widget=forms.Textarea(attrs={"rows": 18, "class": "code-input"}), help_text="保存前会校验字段、证据定位和摘要级限制。")
    class Meta:
        model = ReportItem
        fields = ["summary", "personal_reason", "method_card_json"]
        labels = {"summary": "中文摘要", "personal_reason": "结合本组的说明"}
        widgets = {"summary": forms.Textarea(attrs={"rows": 5}), "personal_reason": forms.Textarea(attrs={"rows": 5})}
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["method_card_json"].initial = json.dumps(self.instance.method_card or {}, ensure_ascii=False, indent=2)
    def clean_method_card_json(self):
        try:
            value = json.loads(self.cleaned_data["method_card_json"] or "{}")
        except json.JSONDecodeError as exc:
            raise ValidationError(f"方法卡必须是合法 JSON：第{exc.lineno}行。") from exc
        if not isinstance(value, dict):
            raise ValidationError("方法卡顶层必须是对象。")
        try:
            from .analysis import validate_card_for_paper
            return validate_card_for_paper(self.instance.paper, value)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        except ImportError as exc:
            raise ValidationError("方法卡校验服务尚未配置，暂不能保存。") from exc
    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.method_card = self.cleaned_data["method_card_json"]
        if commit:
            instance.save()
        return instance
