import html
import re
from urllib.parse import quote
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from .domain import safe_public_link
from .models import Paper

def item_sections(item):
    if item.paper.fulltext_status == Paper.FulltextStatus.MISMATCH:
        return [("来源待复核", "此论文来源身份不匹配，已停止展示旧解读；请管理员核对。")]
    card = item.method_card or {}
    sections = [("中文简述", item.summary), ("匹配原因", item.personal_reason)]
    labels = [("problem", "研究问题"), ("prior_limit", "原有方法限制"), ("innovation", "创新方法"),
              ("method", "方法或装置"), ("validation", "验证依据"), ("findings", "原文结论"),
              ("author_claims", "作者主张"), ("limitations", "限制与待核实信息")]
    sections.extend((label, card.get(key, "")) for key, label in labels)
    for suggestion in card.get("suggestions", []):
        sections.append(("待验证迁移设想 · " + suggestion.get("area", ""), "\n".join(filter(None, [
            suggestion.get("idea"), "必要条件：" + suggestion.get("conditions", "未提供"),
            "建议小实验：" + suggestion.get("experiment", "待设计"), "评价指标：" + suggestion.get("metrics", "待定义")]))))
    for ref in card.get("evidence", []):
        sections.append(("原文证据 · " + ref.get("locator", ref.get("source_id", "")), ref.get("quote", "")))
    return [(title, str(text)) for title, text in sections if text]

def _md(value):
    text = html.escape(str(value or ""), quote=False)
    return re.sub(r"([\\`*\[\]#_])", r"\\\1", text)

def render_report(*, report):
    start = timezone.localtime(report.period_start).strftime("%Y-%m-%d %H:%M")
    end = timezone.localtime(report.period_end).strftime("%Y-%m-%d %H:%M")
    lines = [f"# {_md(report.title)}", "", f"范围：{start} — {end}（北京时间）", f"版本：{report.version} · {report.get_status_display()}", ""]
    if report.notes:
        lines.extend([_md(report.notes), ""])
    for index, item in enumerate(report.items.select_related("paper"), 1):
        paper = item.paper
        level = "全文级解读" if item.method_card.get("evidence_level") == "fulltext" else "摘要级解读" if item.method_card else paper.get_fulltext_status_display()
        lines.extend([f"## {index}. {_md(paper.title)}", "", f"{_md(paper.journal_name)} · {_md(paper.publication_label)} · {level}", ""])
        if paper.doi:
            lines.extend([f"DOI：{_md(paper.doi)}", ""])
        link = safe_public_link(paper.url) or (f"https://doi.org/{paper.doi}" if paper.doi else "")
        if link:
            lines.extend([f"[原文链接]({quote(link, safe=':/?=&%+~')})", ""])
        for heading, text in item_sections(item):
            lines.extend([f"### {_md(heading)}", "", _md(text), ""])
        if not item.method_card and paper.abstract and paper.fulltext_status != Paper.FulltextStatus.MISMATCH:
            lines.extend(["### 原文摘要", "", _md(paper.abstract), ""])
    lines.extend(["---", "研究建议属于待验证设想；阅读深度与证据来源以每篇标注为准。", ""])
    return "\n".join(lines)

def persist_report(report):
    report.markdown_text = render_report(report=report)
    report.save(update_fields=["markdown_text"])
    folder = settings.DIGEST_STATE_DIR / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"report-{report.pk}-v{report.version}.md"
    path.write_text(report.markdown_text, encoding="utf-8")
    return path

def report_url(report):
    return settings.DIGEST_PUBLIC_URL + reverse("report_detail", kwargs={"pk": report.pk})

def render_email(*, report, items, include_abstracts=True):
    selected = items[:report.email_limit]
    lines = [report.title, report.notes, ""]
    blocks = [f'<h1 style="font-size:24px">{html.escape(report.title)}</h1>', f"<p>{html.escape(report.notes)}</p>"]
    for item in selected:
        paper = item.paper
        link = safe_public_link(paper.url) or (f"https://doi.org/{paper.doi}" if paper.doi else "")
        level = "全文级解读" if item.method_card.get("evidence_level") == "fulltext" else "摘要级解读" if item.method_card else paper.get_fulltext_status_display()
        metadata = f"{paper.journal_name} · {paper.publication_label} · {level}"
        lines.extend([paper.title, metadata])
        if paper.doi:
            lines.append("DOI：" + paper.doi)
        if link:
            lines.append(link)
        blocks.append(f"<h2 style=\"font-size:19px\">{html.escape(paper.title)}</h2><p>{html.escape(metadata)}</p>")
        if paper.doi:
            blocks.append(f"<p>DOI：{html.escape(paper.doi)}</p>")
        if link:
            blocks.append(f'<p><a href="{html.escape(link, quote=True)}">阅读原文</a></p>')
        for heading, text in item_sections(item):
            lines.extend([heading, text])
            blocks.append(f"<h3 style=\"font-size:15px\">{html.escape(heading)}</h3><p>{html.escape(text).replace(chr(10), '<br>')}</p>")
        if include_abstracts and not item.method_card and not paper.chinese_summary and paper.abstract and paper.fulltext_status != Paper.FulltextStatus.MISMATCH:
            lines.extend(["原文摘要", paper.abstract])
            blocks.append(f"<p>{html.escape(paper.abstract)}</p>")
    remaining = max(len(items) - len(selected), 0)
    url = report_url(report)
    lines.extend([f"还有{remaining}篇；查看完整报告：{url}" if remaining else f"报告归档：{url}", "在研究画像页面可暂停邮件；迁移建议均待验证。"])
    blocks.append(f'<hr><p><a href="{html.escape(url, quote=True)}">查看完整报告（{len(items)}篇）</a></p><p>在研究画像页面可暂停邮件；迁移建议均待验证。</p>')
    return "\n\n".join(lines), '<!doctype html><html lang="zh-CN"><body style="font-family:sans-serif;max-width:760px;margin:auto;line-height:1.7">' + "".join(blocks) + "</body></html>"
