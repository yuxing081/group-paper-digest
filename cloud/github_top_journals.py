"""Independent, explicitly opted-in Nature / Science / Cell edition. No topic filters."""
import argparse
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from hashlib import sha256
from html import escape, unescape
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

if __package__:
    from .github_digest import DOI, ROOT, ZONE, State, unique_fields
else:
    from github_digest import DOI, ROOT, ZONE, State, unique_fields

PREFIX = "top-journals/"
CONFIG = "subscriptions/top-journals-recipients.json"
JOURNALS = {
    "Nature": (("0028-0836", "1476-4687"), "10.1038/s41586-"),
    "Science": (("0036-8075", "1095-9203"), "10.1126/science."),
    "Cell": (("0092-8674", "1097-4172"), "10.1016/j.cell."),
}
FIELDS = {
    "background_zh": "研究背景", "methods_zh": "具体研究方法",
    "research_zh": "研究内容", "results_zh": "结果与结论",
}
DAYS = 7
MAX_RESULTS = 100
REJECT_TITLE = re.compile(
    r"^(?:(?:author|publisher)\s+)?(?:corrigendum|correction|errat[au]m|"
    r"retraction|expression of concern|editorial|news (?:and|&)\s+views|"
    r"research highlight|perspective|comment on|reply to|obituary)\b", re.I)
REJECT_TYPE = re.compile(
    r"\b(?:review|editorial|comment(?:ary)?|erratum|corrigendum|"
    r"correction|retraction|news|perspective|obituary|preprint|book)\b", re.I)
EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_\x60{|}~-]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}", re.I)
HEX_SHA = re.compile(r"[0-9a-f]{40}")


def text(raw):
    if not isinstance(raw, str):
        return ""
    return " ".join(re.sub(r"<[^>]{1,120}>", "", unescape(raw)).split())


def abstract(index):
    if not isinstance(index, dict):
        return ""
    positions = {}
    for word, slots in index.items():
        if not isinstance(word, str) or not isinstance(slots, list):
            return ""
        for i in slots:
            if type(i) is not int or not 0 <= i < 4000 or i in positions:
                return ""
            positions[i] = word
    if sorted(positions) != list(range(len(positions))):
        return ""
    value = text(" ".join(positions[i] for i in range(len(positions))))
    return value if 120 <= len(value) <= 24000 else ""


def window(day):
    return (date.fromisoformat(day) - timedelta(days=DAYS - 1)).isoformat()


def date_ok(value, day):
    try:
        return date.fromisoformat(value).isoformat() == value and window(day) <= value <= day
    except (ValueError, TypeError):
        return False


def candidate(record, journal, day):
    issns, prefix = JOURNALS[journal]
    location = record.get("primary_location") or {}
    source = location.get("source") or {}
    if source.get("type") != "journal" or not set(source.get("issn") or ()) & set(issns):
        return None
    raw_type = location.get("raw_type") or ""
    if (record.get("type") != "article" or record.get("is_retracted") is not False
            or record.get("is_paratext") is not False
            or REJECT_TYPE.search(str(raw_type))):
        return None
    title = text(record.get("title"))
    doi = str(record.get("doi") or "").strip().lower().removeprefix("https://doi.org/")
    publication_date = record.get("publication_date")
    if (not title or REJECT_TITLE.search(title) or not DOI.fullmatch(doi)
            or not doi.startswith(prefix) or not date_ok(publication_date, day)):
        return None
    evidence = abstract(record.get("abstract_inverted_index"))
    if not evidence:
        return None
    return {"doi": doi, "title": title, "journal": journal, "abstract": evidence,
            "publication_date": publication_date, "evidence_source": "OpenAlex abstract"}


def fetch_works(journal, day, key):
    filters = [
        "primary_location.source.issn:" + "|".join(JOURNALS[journal][0]),
        f"from_publication_date:{window(day)}", f"to_publication_date:{day}",
        "type:article", "has_doi:true", "has_abstract:true",
        "is_retracted:false", "is_paratext:false",
    ]
    query = urlencode({"filter": ",".join(filters), "per_page": MAX_RESULTS,
                       "sort": "publication_date:desc",
                       "select": "doi,title,publication_date,type,is_retracted,is_paratext,primary_location,abstract_inverted_index",
                       "api_key": key})
    req = Request(f"https://api.openalex.org/works?{query}", headers={"Accept": "application/json"})
    with urlopen(req, timeout=22) as f:
        obj = json.load(f)
    found, count = obj["results"], obj["meta"]["count"]
    if not isinstance(found, list) or type(count) is not int or count < len(found):
        raise ValueError("invalid OpenAlex response")
    return found, count > len(found)


def rows_by_doi(packet, day):
    if packet["date"] != day or packet["kind"] != "assistant_top_journals_packet":
        raise ValueError("wrong journal packet identity")
    rows = packet["items"]
    if not isinstance(rows, list) or len(rows) > len(JOURNALS) or packet["status"] != ("ready" if rows else "empty"):
        raise ValueError("bad journal packet")
    by_doi, journals = {}, set()
    for row in rows:
        doi, journal = row["doi"], row["journal"]
        if (not isinstance(doi, str) or doi != doi.lower() or not DOI.fullmatch(doi)
                or journal not in JOURNALS or not doi.startswith(JOURNALS[journal][1])
                or journal in journals or doi in by_doi or not date_ok(row["publication_date"], day)
                or not isinstance(row["title"], str) or not row["title"].strip()
                or not isinstance(row["abstract"], str) or not 120 <= len(row["abstract"].strip()) <= 24000
                or row.get("evidence_source") != "OpenAlex abstract"):
            raise ValueError("bad journal evidence")
        by_doi[doi] = row
        journals.add(journal)
    return by_doi


def explanations(data, packet_sha, day, expected):
    if (data["packet_sha"] != packet_sha or not HEX_SHA.fullmatch(packet_sha)
            or data["date"] != day or not isinstance(data["items"], list)
            or len(data["items"]) != len(expected)):
        raise ValueError("journal explanation belongs to another packet")
    result = {}
    for row in data["items"]:
        doi = row["doi"]
        if doi not in expected or doi in result or set(row) != ({"doi"} | FIELDS.keys()):
            raise ValueError("bad journal explanation coverage")
        detail = {}
        for key in FIELDS:
            value = row[key]
            if not isinstance(value, str):
                raise ValueError("bad journal explanation section")
            visible = len(re.sub(r"\s+", "", value))
            if not 12 <= visible <= 250 or len(re.findall(r"[\u3400-\u9fff]", value)) < 8:
                raise ValueError("bad journal explanation section length")
            detail[key] = value.strip()
        total = sum(len(re.sub(r"\s+", "", x)) for x in detail.values())
        if not 180 <= total <= 800:
            raise ValueError("bad journal explanation total length")
        result[doi] = detail
    return result


def approved(raw):
    config = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(config, dict) or set(config) != {"enabled", "recipients"} or type(config["enabled"]) is not bool:
        raise ValueError("invalid journal approval config")
    values = config["recipients"]
    if not isinstance(values, list) or len(values) > 50:
        raise ValueError("invalid journal recipient list")
    if any(not isinstance(x, str) or not EMAIL.fullmatch(x) or ".." in x or len(x) > 254 for x in values):
        raise ValueError("invalid journal email")
    emails = {x.lower() for x in values}
    if len(emails) != len(values):
        raise ValueError("duplicate journal recipient")
    return emails if config["enabled"] else set()


def approved_local():
    return approved((ROOT / CONFIG).read_text(encoding="utf-8"))


def approved_current(state):
    url = f"https://api.github.com/repos/{state.repo}/contents/{CONFIG}?ref=main"
    req = Request(url, headers={"Authorization": f"Bearer {state.token}",
                               "Accept": "application/vnd.github.raw+json"})
    try:
        with urlopen(req, timeout=22) as f:
            return approved(f.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            return set()
        raise


def ledger_snapshot(state):
    ledger, sha = state.get(PREFIX + "delivery-ledger.json")
    if ledger is None and sha is None:
        return {"by_recipient": {}}, None
    if not sha or not isinstance(ledger, dict) or set(ledger) != {"by_recipient"} or not isinstance(ledger["by_recipient"], dict):
        raise ValueError("bad journal delivery ledger")
    for key, days in ledger["by_recipient"].items():
        if not re.fullmatch(r"[0-9a-f]{64}", key) or not isinstance(days, dict):
            raise ValueError("bad journal delivery ledger recipient")
        for day, batch in days.items():
            if (date.fromisoformat(day).isoformat() != day
                    or batch["status"] not in ("sending", "sent", "uncertain")
                    or not batch["dois"] or any(not DOI.fullmatch(d) for d in batch["dois"])):
                raise ValueError("bad journal delivery batch")
    return ledger, sha


def collect(state, day, key):
    path = f"{PREFIX}packets/{day}.json"
    if state.get(path)[1]:
        print("Journal packet already exists; left unchanged.")
        return
    if not key:
        raise ValueError("OpenAlex key required for journal edition")
    ledger, _ = ledger_snapshot(state)
    blocked = {d for days in ledger["by_recipient"].values()
               for batch in days.values() for d in batch["dois"]}
    selected, coverage = [], {}
    for journal in JOURNALS:
        try:
            records, truncated = fetch_works(journal, day, key)
            valid = [item for row in records if (item := candidate(row, journal, day)) and item["doi"] not in blocked]
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            print(f"::warning::{journal} collection incomplete ({type(exc).__name__}).")
            coverage[journal] = "unavailable"
            continue
        coverage[journal] = "partial" if truncated else "queried"
        if valid:
            selected.append(min(valid, key=lambda x: (-date.fromisoformat(x["publication_date"]).toordinal(), x["doi"])))
    if not selected and any(x != "queried" for x in coverage.values()):
        raise RuntimeError("incomplete zero-paper journal collection; no packet")
    packet = {"kind": "assistant_top_journals_packet", "date": day,
              "status": "ready" if selected else "empty", "items": selected, "coverage": coverage}
    rows_by_doi(packet, day)
    state.put(path, packet)
    print(f"Journal packet: {len(selected)} paper(s); query coverage: {coverage}.")


def email_message(rows, detail, day, sender, recipient):
    msg = EmailMessage()
    msg["Subject"] = f"课题组新论文 · Nature / Science / Cell · {day}"
    msg["From"], msg["To"] = sender, recipient
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(domain="group-paper-digest.local")
    intro = "三刊新论文精选，每刊最多 1 篇。解读依据可核实的英文摘要，不代表已查阅全文。"
    plain, rich = [intro], [f"<p>{intro}</p>"]
    for doi, row in rows.items():
        url = "https://doi.org/" + quote(doi, safe="/")
        meta = f"{row['journal']} | {row['publication_date']}（OpenAlex 记录日期）"
        head = row["title"]
        sections = "\n".join(f"{label}：{detail[doi][key]}" for key, label in FIELDS.items())
        plain.append(f"{head}\n{meta}\n原文：{url}\n\n{sections}")
        parts = "".join(f"<p><strong>{label}</strong>：{escape(detail[doi][key])}</p>"
                        for key, label in FIELDS.items())
        rich.append(f"<section><h2>{escape(head)}</h2><p>{escape(meta)}<br>"
                    f"原文：<a href=\"{escape(url, quote=True)}\">{escape(doi)}</a></p>{parts}</section>")
    msg.set_content("\n\n".join(plain))
    msg.add_alternative("<html><body>" + "<hr>".join(rich) + "</body></html>", subtype="html")
    return msg


def deliver_one(state, day, rows, detail, packet_sha, summary_sha, recipient):
    key = sha256(recipient.encode("ascii")).hexdigest()
    ledger, ledger_sha = ledger_snapshot(state)
    days = ledger["by_recipient"].setdefault(key, {})
    if day in days:
        return False
    blocked = {d for b in days.values() for d in b["dois"]}
    rows = {d: row for d, row in rows.items() if d not in blocked}
    if not rows:
        return False
    required = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM")
    if any(not os.environ.get(k) for k in required):
        raise ValueError("SMTP configuration incomplete")
    port = int(os.environ["SMTP_PORT"])
    if port not in (465, 587):
        raise ValueError("SMTP encryption required")
    msg = email_message(rows, detail, day, os.environ["SMTP_FROM"], recipient)
    ctx = ssl.create_default_context()
    server = (smtplib.SMTP_SSL(os.environ["SMTP_HOST"], port, context=ctx, timeout=25) if port == 465
              else smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=25))
    try:
        if port == 587:
            server.starttls(context=ctx)
        server.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        # Re-read consent from main immediately before acquiring the send lease.
        if recipient not in approved_current(state):
            return False
        days[day] = batch = {"status": "sending", "dois": list(rows), "packet_sha": packet_sha,
                             "summary_sha": summary_sha, "message_id": msg["Message-ID"]}
        lease = state.put(PREFIX + "delivery-ledger.json", ledger, ledger_sha)
        if not lease:
            raise RuntimeError("unconfirmed delivery lease")
        try:
            if server.send_message(msg, to_addrs=[recipient]):
                raise smtplib.SMTPException("recipient refused")
        except (smtplib.SMTPException, OSError):
            batch["status"] = "uncertain"
            state.put(PREFIX + "delivery-ledger.json", ledger, lease)
            raise RuntimeError("SMTP uncertain; no automatic retry") from None
        batch["status"] = "sent"
        state.put(PREFIX + "delivery-ledger.json", ledger, lease)
        return True
    finally:
        server.close()


def delivery(state, day, *, output=None):
    packet, packet_sha = state.get(f"{PREFIX}packets/{day}.json")
    if not packet_sha:
        print("No dated journal packet.")
        return
    rows = rows_by_doi(packet, day)
    if not rows:
        print("No eligible journal papers.")
        return
    summary, summary_sha = state.get(f"{PREFIX}summaries/{day}.json")
    if not summary_sha:
        print("Journal explanation not ready; no mail.")
        return
    detail = explanations(summary, packet_sha, day, rows)
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(email_message(rows, detail, day, "preview@example.invalid",
                                         "recipient@example.invalid").as_bytes())
        return
    recipients = approved_local() & approved_current(state)
    accepted, failures = 0, 0
    for email in sorted(recipients):
        if datetime.now(ZONE).date().isoformat() != day:
            raise RuntimeError("journal send crossed Beijing midnight")
        try:
            accepted += deliver_one(state, day, rows, detail, packet_sha, summary_sha, email)
        except Exception as exc:
            failures += 1
            print(f"::error::Journal delivery stopped for one recipient ({type(exc).__name__}).")
    print(f"Journal edition: {accepted} SMTP acceptance(s), {failures} error(s); inbox delivery unverified.")
    if failures:
        raise RuntimeError("one or more journal deliveries failed")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["collect", "preview", "send", "validate"])
    parser.add_argument("--output", type=Path, default=Path("top-journals-preview.eml"))
    args = parser.parse_args(argv)
    if args.mode == "validate":
        approved_local()
        return
    day = datetime.now(ZONE).date().isoformat()
    if args.mode == "send" and not approved_local():
        print("No enabled and approved journal recipients; no mail.")
        return
    state = State()
    if args.mode == "collect":
        collect(state, day, os.environ.get("OPENALEX_API_KEY", "").strip())
    else:
        delivery(state, day, output=args.output if args.mode == "preview" else None)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"::error::Journal edition stopped ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(1)
