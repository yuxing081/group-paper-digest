"""Idempotently seed the journal catalogue and shared research areas."""
from django.core.management.base import BaseCommand
from django.utils import timezone

from digest.models import BriefingSchedule, Journal, ResearchArea


daily_journals = [
    ("ACS Energy Letters", "2380-8195", [], ""),
    ("Powder Technology", "0032-5910", ["1873-328X"], ""),
    ("Journal of Fluid Mechanics", "0022-1120", ["1469-7645"], ""),
    ("Chemical Engineering Science", "0009-2509", ["1873-4405"], ""),
    ("Corrosion Science", "0010-938X", ["1879-0496"], ""),
    ("Energy", "0360-5442", ["1873-6785"], ""),
]

top_journals = [
    ("Nature", "0028-0836", ["1476-4687"], "https://www.nature.com/nature.rss"),
    ("Science", "0036-8075", ["1095-9203"], ""),
    ("Cell", "0092-8674", ["1097-4172"], ""),
    ("Nature Energy", "2058-7546", [], "https://www.nature.com/nenergy.rss"),
    ("Nature Materials", "1476-1122", ["1476-4660"], "https://www.nature.com/nmat.rss"),
    ("Nature Methods", "1548-7091", ["1548-7105"], "https://www.nature.com/nmeth.rss"),
    ("Nature Computational Science", "2662-8457", [], "https://www.nature.com/natcomputsci.rss"),
    ("Nature Communications", "2041-1723", [], "https://www.nature.com/ncomms.rss"),
    ("Science Advances", "2375-2548", [], ""),
    ("Joule", "2542-4351", ["2542-4785"], ""),
    ("Matter", "2590-2385", ["2590-2393"], ""),
]

research_areas = [
    ("颗粒动力学", "微米或亚微米颗粒的碰撞、黏附、沉积、破碎与接触动力学。"),
    ("电化学腐蚀在线监测", "腐蚀过程的电化学信号、在线观测与状态识别。"),
    ("固体颗粒热储能", "固体颗粒材料的高温显热储存、输运、传热与循环行为。"),
    ("导电耐火砖储能", "导电耐火材料中的电热转换、储热与热循环行为。"),
]


class Command(BaseCommand):
    help = "创建或补齐默认期刊、研究方向和双周计划；不会创建用户。"

    def add_arguments(self, parser):
        parser.add_argument("--enable-briefing", action="store_true", help="启用双周简报生成计划")
        parser.add_argument("--refresh-defaults", action="store_true", help="显式重置已有默认期刊的名称、别名、RSS和白名单标记")

    def handle(self, *args, **options):
        created_journals = 0
        updated_journals = 0
        top_issns = {entry[1] for entry in top_journals}
        for name, issn, aliases, rss_url in daily_journals + top_journals:
            defaults = {"name": name, "issn_aliases": aliases, "is_top": issn in top_issns}
            if rss_url:
                defaults["rss_url"] = rss_url
            journal, created = Journal.objects.get_or_create(issn=issn, defaults=defaults)
            if created:
                created_journals += 1
            elif options["refresh_defaults"]:
                changed_fields = []
                if journal.name != name:
                    journal.name = name
                    changed_fields.append("name")
                if journal.issn_aliases != aliases:
                    journal.issn_aliases = aliases
                    changed_fields.append("issn_aliases")
                if journal.is_top != defaults["is_top"]:
                    journal.is_top = defaults["is_top"]
                    changed_fields.append("is_top")
                if journal.rss_url != rss_url:
                    journal.rss_url = rss_url
                    changed_fields.append("rss_url")
                if changed_fields:
                    journal.save(update_fields=changed_fields)
                    updated_journals += 1

        created_areas = 0
        for name, description in research_areas:
            _, created = ResearchArea.objects.get_or_create(name=name, defaults={"description": description})
            if created:
                created_areas += 1

        schedule, _ = BriefingSchedule.objects.get_or_create(name="default", defaults={"next_due_at": timezone.now()})
        if options["enable_briefing"] and not schedule.enabled:
            schedule.enabled = True
            schedule.save(update_fields=["enabled"])

        self.stdout.write(self.style.SUCCESS(
            f"目录完成：期刊新增 {created_journals}、补齐 {updated_journals}；研究方向新增 {created_areas}；"
            f"双周计划={'启用' if schedule.enabled else '未启用'}。"
        ))
