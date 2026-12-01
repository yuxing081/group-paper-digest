"""GitHub Actions bridge. Evidence and summaries are immutable per Beijing date."""
import argparse
import base64
from dataclasses import asdict
from datetime import datetime
from email.message import EmailMessage
from html import escape
from email.utils import formatdate, make_msgid
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

if __package__:
    from .subscriptions import is_approved, load_subscriptions, parse_subscription, unique_fields, ID
else:
    from subscriptions import is_approved, load_subscriptions, parse_subscription, unique_fields, ID

STATE_REF = "digest-state"
RECIPIENT = "yuxing081@outlook.com"
ROOT = Path(__file__).resolve().parents[1]
ZONE = ZoneInfo("Asia/Shanghai")
DOI = re.compile(r"10\.\d{4,9}/[^\s]+", re.I)


class MemberState:
    """Isolate a member's delivery lease, packets and summaries from everyone else."""
    def __init__(self, base, member, *, use_existing_ledger=False):
        self.base = base
        self.prefix = f"members/{member}/"
        self.use_existing_ledger = use_existing_ledger

    def path(self, path):
        if self.use_existing_ledger and path == "delivery-ledger.json":
            return path
        return self.prefix + path

    def get(self, path):
        return self.base.get(self.path(path))

    def put(self, path, obj, sha=None):
        return self.base.put(self.path(path), obj, sha)


class State:
    def __init__(self):
        self.repo = os.environ["GITHUB_REPOSITORY"]
        self.base = f"https://api.github.com/repos/{self.repo}/contents/automation-state"
        self.token = os.environ["GH_TOKEN"]

    def request(self, path, *, body=None, query=None):
        url = self.base + "/" + quote(path, safe="/")
        if query:
            url += "?" + urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        req = Request(url, data=data, method="GET" if data is None else "PUT", headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
        })
        with urlopen(req, timeout=30) as response:
            return json.load(response)

    def get(self, path):
        try:
            obj = self.request(path, query={"ref": STATE_REF})
        except HTTPError as exc:
            if exc.code == 404:
                return None, None
            raise
        return json.loads(base64.b64decode(obj["content"])), obj["sha"]

    def still_authorized(self, profile):
        """A queued first issue must not outlive a revocation on the main branch."""
        def get_named_file(relative):
            url = f"https://api.github.com/repos/{self.repo}/contents/" + quote(relative, safe="/") + "?ref=main"
            req = Request(url, headers={"Authorization": f"Bearer {self.token}",
                           "Accept": "application/vnd.github+json"})
            with urlopen(req, timeout=30) as response:
                item = json.load(response)
            return base64.b64decode(item["content"]).decode("utf-8")
        try:
            current = parse_subscription(profile.member, json.loads(
                get_named_file(f"subscriptions/members/{profile.member}.json"), object_pairs_hook=unique_fields))
            approvals = get_named_file("subscriptions/approved-recipients.json")
        except HTTPError as exc:
            if exc.code == 404:
                return False
            raise
        return profile.fingerprint == current.fingerprint and is_approved(current, approvals)

    def put(self, path, obj, sha=None):
        raw = json.dumps(obj, ensure_ascii=False, indent=2).encode() + b"\n"
        body = {"message": f"Digest state: {path}", "branch": STATE_REF,
                "content": base64.b64encode(raw).decode()}
        if sha is not None:
            body["sha"] = sha
        return self.request(path, body=body)["content"]["sha"]


def items(packet, day):
    if packet["date"] != day or packet["kind"] != "assistant_daily_packet":
        raise ValueError("packet identity mismatch")
    rows = packet["items"]
    if not isinstance(rows, list) or len(rows) > 3 or packet["status"] != ("ready" if rows else "empty"):
        raise ValueError("invalid packet")
    ids = [r["doi"].strip().lower() for r in rows]
    if len(set(ids)) != len(ids) or any(not DOI.fullmatch(i) for i in ids):
        raise ValueError("invalid or duplicate DOI")
    if any(not all(isinstance(r[k], str) and r[k].strip()
                   for k in ("title", "abstract", "publication_label", "match_reason"))
           for r in rows):
        raise ValueError("missing evidence")
    return dict(zip(ids, rows))


def summaries(response, sha, day, ids):
    if response["packet_sha"] != sha or response["date"] != day:
        raise ValueError("summary belongs to another packet")
    rows = response["items"]
    output = {}
    for row in rows:
        doi = row["doi"].strip().lower()
        value = row["summary_zh"].strip()
        visible = len(re.sub(r"\s+", "", value))
        if (doi in output or not 150 <= visible <= 250
                or len(re.findall(r"[\u3400-\u9fff]", value)) < 60):
            raise ValueError("invalid Chinese explanation")
        output[doi] = value
    if set(output) != set(ids):
        raise ValueError("summary DOI coverage differs")
    return output


def read_ledger(state):
    ledger, sha = state.get("delivery-ledger.json")
    if not sha or not isinstance(ledger, dict) or not isinstance(ledger.get("batches"), dict):
        raise ValueError("persistent ledger missing or invalid")
    for day, batch in ledger["batches"].items():
        if (batch["status"] not in {"sending", "sent", "uncertain"} or not batch["dois"]
                or any(not DOI.fullmatch(d) for d in batch["dois"])):
            raise ValueError("invalid batch state")
    return ledger, sha


def active_providers(env):
    return ["crossref", "openalex"] if env.get("OPENALEX_API_KEY", "").strip() else ["crossref"]


def collect(state, day, member=None):
    if state.get(f"packets/{day}.json")[1]:
        print("Packet already exists; left unchanged.")
        return
    if member and member.email != RECIPIENT and not state.get("delivery-ledger.json")[1]:
        state.put("delivery-ledger.json", {"batches": {}})
    ledger, _ = read_ledger(state)
    blocked = {"sent_dois": [], "uncertain_dois": []}
    for batch in ledger["batches"].values():
        key = "sent_dois" if batch["status"] == "sent" else "uncertain_dois"
        blocked[key].extend(batch["dois"])
    with tempfile.TemporaryDirectory() as td:
        staging = Path(td)
        (staging / "sent-ledger.json").write_text(json.dumps(blocked), encoding="utf-8")
        # Rotate the first direction deterministically by the Beijing calendar date.
        start = (datetime.fromisoformat(day).date().toordinal() % 4)
        source = ROOT / "当前脚本"
        providers = active_providers(os.environ)
        print("Requested sources:", ", ".join(providers), flush=True)
        filters = {k: v for k, v in asdict(member).items() if k not in ("email", "email_enabled", "member")} if member else None
        result = subprocess.run([sys.executable, "scripts/prepare_assistant_daily.py",
                                 "--providers", *providers],
                                cwd=source, check=True, capture_output=True, text=True, timeout=240 if member else None,
                                env={**os.environ, "ASSISTANT_DAILY_STATE_DIR": td,
                                     "DIGEST_DIRECTION_START": str(start),
                                     "DIGEST_MEMBER_FILTER": json.dumps(filters) if member else ""})
        info = json.loads(result.stdout)
        packet = json.loads(Path(info["packet_path"]).read_text(encoding="utf-8"))
    items(packet, day)
    # The cloud contract does not need recipient, local database paths or a copy of the ledger.
    clean = {k: packet[k] for k in ("kind", "date", "status", "items")}
    if member:
        clean["subscription_sha"] = member.fingerprint
    stats = packet.get("collection", {})
    for key in ("created", "updated", "requests", "failed_sources", "partial_sources", "skipped_sources"):
        value = stats.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            print(f"{key}: {value}")
    # Store the sanitizer's output only, never raw provider error text or URL query strings.
    coverage = coverage_counts(stats)
    coverage["providers"] = providers
    coverage["metadata_only"] = len(packet.get("metadata_only", []))
    print("Collection coverage:", json.dumps(coverage), flush=True)
    clean["coverage"] = coverage
    if not clean["items"] and coverage["incomplete_or_failed"]:
        raise RuntimeError("incomplete collection with no eligible evidence; leave date open for retry")
    state.put(f"packets/{day}.json", clean)
    print(f"Published packet: {len(clean['items'])} eligible items. Coverage: {coverage}.")


def coverage_counts(stats):
    # Provider/reporting revisions have used either a list or a dict of source outcomes.
    # Only carry counts; don't publish provider credentials, exceptions or URLs.
    problem_keys = {"partial", "partial_queries", "errors", "failed", "failures", "truncated",
                    "truncated_queries", "error", "incomplete", "incomplete_queries",
                    "partial_sources", "failed_sources", "skipped_sources"}
    problem_values = {"partial", "incomplete", "truncated", "failed", "error",
                      "rate_limited", "auth_failed", "http_error"}
    def problem(v):
        if isinstance(v, dict):
            return any((str(k).lower() in problem_keys and bool(x))
                       or (str(k).lower() == "status" and isinstance(x, str)
                           and x.lower() in problem_values) or problem(x)
                       for k, x in v.items())
        if isinstance(v, list):
            return any(problem(x) for x in v)
        return False
    return {"incomplete_or_failed": problem(stats)}


def message(rows, zh, day, sender, recipient=RECIPIENT):
    email = EmailMessage()
    email["Subject"] = f"课题组论文日报 · {day}"
    email["From"] = sender
    email["To"] = recipient
    email["Date"] = formatdate(usegmt=True)
    email["Message-ID"] = make_msgid(domain="group-paper-digest.local")
    plain, rich = [], []
    for n, (doi, row) in enumerate(rows.items(), 1):
        doi_url = "https://doi.org/" + quote(doi, safe="/")
        head = f"{n}. {row['title']}"
        meta = f"{row.get('journal') or '期刊未知'} | {row['publication_label']} | 英文摘要"
        plain.append(f"{head}\n{meta}\n原文：{doi_url}\n\n{zh[doi]}")
        rich.append(
            f"<section><h2 style='font-size:18px'>{escape(head)}</h2>"
            f"<p>{escape(meta)}<br>原文：<a href=\"{escape(doi_url, quote=True)}\">{escape(doi)}</a></p>"
            f"<p>{escape(zh[doi])}</p></section>"
        )
    email.set_content("\n\n".join(plain))
    email.add_alternative("<html><body>" + "<hr>".join(rich) + "</body></html>", subtype="html")
    return email


def delivery(state, day, mode, output, *, require_preview=False, member=None, approved_config=None):
    def unavailable(reason):
        print(reason, flush=True)
        if mode == "preview" and require_preview:
            raise RuntimeError("requested preview could not be rendered")

    packet, packet_sha = state.get(f"packets/{day}.json")
    if not packet_sha:
        unavailable("No packet today; no mail.")
        return
    if member and packet.get("subscription_sha") != member.fingerprint:
        unavailable("Subscription changed since collection; wait for the next packet.")
        return
    rows = items(packet, day)
    if not rows:
        unavailable("No eligible items in packet; no mail.")
        return
    response, summary_sha = state.get(f"summaries/{day}.json")
    if not summary_sha:
        unavailable("Summary not ready; no mail.")
        return
    zh = summaries(response, packet_sha, day, rows)
    if mode == "preview":
        mail = message(rows, zh, day, "preview@example.invalid", "recipient@example.invalid" if member else RECIPIENT)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(mail.as_bytes())
        print("Preview rendered; no SMTP and no receipt.")
        return

    if member and not (member.email_enabled and (
            member.email == RECIPIENT or is_approved(member, approved_config if approved_config is not None else os.environ.get("DIGEST_APPROVED_RECIPIENTS")))):
        print("No approved delivery for this member; no mail.")
        return
    recipient = member.email if member else RECIPIENT
    ledger, ledger_sha = read_ledger(state)
    if day in ledger["batches"]:
        print("Today is already reserved or finalized; no retry.")
        return
    blocked = {d for batch in ledger["batches"].values() for d in batch["dois"]}
    rows = {d: row for d, row in rows.items() if d not in blocked}
    if not rows:
        print("Every item is already reserved or sent; no mail.")
        return
    required = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM")
    if any(not os.environ.get(k) for k in required):
        raise ValueError("SMTP config incomplete; nothing reserved or sent")
    sender = os.environ["SMTP_FROM"]
    port = int(os.environ["SMTP_PORT"])
    if port not in (465, 587):
        raise ValueError("use SMTP TLS port 465 or STARTTLS port 587")
    mail = message(rows, zh, day, sender, recipient)
    ctx = ssl.create_default_context()
    transport = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    options = {"context": ctx} if port == 465 else {}
    server = transport(os.environ["SMTP_HOST"], port, timeout=25, **options)
    try:
        if port == 587:
            server.starttls(context=ctx)
        server.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        batch = {"status": "sending", "dois": list(rows), "packet_sha": packet_sha,
                 "summary_sha": summary_sha, "message_id": mail["Message-ID"]}
        ledger["batches"][day] = batch
        # CAS is mandatory. Never send on an unsuccessful or ambiguous state-write response.
        lease = state.put("delivery-ledger.json", ledger, ledger_sha)
        try:
            if server.send_message(mail, to_addrs=[recipient]):
                raise smtplib.SMTPException("recipient failed")
        except (smtplib.SMTPException, OSError):
            batch["status"] = "uncertain"
            state.put("delivery-ledger.json", ledger, lease)
            raise RuntimeError("SMTP result uncertain; no automatic retry") from None
        batch["status"] = "sent"
        state.put("delivery-ledger.json", ledger, lease)
        print("SMTP accepted; inbox delivery not verified.")
    finally:
        server.close()


def versioned_approvals():
    path = ROOT / "subscriptions" / "approved-recipients.json"
    return path.read_text(encoding="utf-8") if path.is_file() else "{}"


def added_members(before, after):
    if any(not re.fullmatch(r"[0-9a-f]{40}", ref) or ref == "0" * 40 for ref in (before, after)):
        raise ValueError("invalid push comparison")
    result = subprocess.run(["git", "diff", "--name-only", "--diff-filter=A", "-z",
                             before, after, "--", "subscriptions/members/"],
                            cwd=ROOT, check=True, capture_output=True, text=True)
    members = set()
    for name in result.stdout.split("\0"):
        p = Path(name)
        if name and p.parent.as_posix() == "subscriptions/members" and p.suffix == ".json" and ID.fullmatch(p.stem):
            members.add(p.stem)
    return members


def onboarding_profiles(configured, before, after, approvals):
    """Only new, explicitly approved profiles belong in the immediate run."""
    return [configured[k] for k in sorted(added_members(before, after))
            if k in configured and configured[k].email != RECIPIENT
            and is_approved(configured[k], approvals)]


def collect_onboarding(state, day, profiles):
    # A failure in one new profile must not prevent already-ready siblings.
    for member in profiles:
        try:
            collect(MemberState(state, member.member), day, member)
        except Exception as exc:
            print(f"::error::New profile {member.member} collection stopped ({type(exc).__name__}).", file=sys.stderr)


def onboard(state, day, profiles, approvals, timeout=720, interval=15):
    """Wait briefly for Dot, then use the same delivery and deduplication path as a daily send."""
    pending = {p.member: p for p in profiles if p.email != RECIPIENT and is_approved(p, approvals)}
    deadline = time.monotonic() + timeout
    while pending:
        # Never treat yesterday's packet as today's first send, including a run that crosses midnight.
        if datetime.now(ZONE).date().isoformat() != day:
            raise RuntimeError("onboarding crossed Beijing midnight")
        for key, profile in list(pending.items()):
            scoped = MemberState(state, key)
            packet, sha = scoped.get(f"packets/{day}.json")
            if not sha or packet.get("subscription_sha") != profile.fingerprint:
                continue
            if not items(packet, day):
                print(f"Profile {key}: no eligible first issue; no mail.", flush=True)
                del pending[key]
                continue
            if not scoped.get(f"summaries/{day}.json")[1]:
                continue
            if state.still_authorized(profile):
                delivery(scoped, day, "send", Path("unused"), member=profile, approved_config=approvals)
            else:
                print(f"Profile {key}: subscription changed or was revoked; no mail.", flush=True)
            del pending[key]
        if not pending:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("onboarding packet or summary not available in this run")
        time.sleep(interval)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", nargs="?", choices=["collect", "preview", "send"])
    p.add_argument("--output", type=Path, default=Path("digest-preview.eml"))
    p.add_argument("--require-preview", action="store_true")
    p.add_argument("--member", help="Personal profile ID, or all for each configured member")
    p.add_argument("--validate-members", action="store_true")
    p.add_argument("--owner-only", action="store_true")
    p.add_argument("--approved-members-only", action="store_true")
    p.add_argument("--onboarding-before")
    p.add_argument("--onboarding-after")

    args = p.parse_args()
    is_onboarding = args.onboarding_before is not None or args.onboarding_after is not None
    if is_onboarding and not (args.onboarding_before and args.onboarding_after):
        p.error("onboarding requires both push revisions")
    selectors = sum((bool(args.member), args.owner_only, args.approved_members_only, is_onboarding))
    if (selectors > 1
            or ((args.owner_only or args.approved_members_only) and args.mode != "send")
            or (is_onboarding and args.mode not in {"collect", "send"})):
        p.error("invalid or incompatible profile selector")
    configured = load_subscriptions(ROOT / "subscriptions" / "members")
    if args.validate_members:
        if args.member:
            p.error("--validate-members cannot be combined with --member")
        approval_map = json.loads(versioned_approvals(), object_pairs_hook=unique_fields)
        if not isinstance(approval_map, dict) or any(k not in configured or configured[k].email == RECIPIENT
                or not isinstance(v, str) or v.lower() != configured[k].email for k, v in approval_map.items()):
            p.error("approved-recipient file does not match named member subscriptions")
        print(f"Validated {len(configured)} personal subscription(s).")
        return
    if args.mode is None:
        p.error("a digest mode is required")
    if args.require_preview and args.mode != "preview":
        p.error("--require-preview needs preview mode")
    day = datetime.now(ZONE).date().isoformat()
    state = State()
    if is_onboarding:
        approvals = versioned_approvals()
        selected = onboarding_profiles(configured, args.onboarding_before, args.onboarding_after, approvals)
        if args.mode == "collect":
            collect_onboarding(state, day, selected)
        else:
            onboard(state, day, selected, approvals)
    elif args.approved_members_only:
        approval = versioned_approvals()
        failed = False
        for member in configured.values():
            if member.email == RECIPIENT or not is_approved(member, approval):
                continue
            try:
                if not state.still_authorized(member):
                    continue
                delivery(MemberState(state, member.member), day, "send", args.output,
                         member=member, approved_config=approval)
            except Exception as exc:
                print(f"::error::Profile {member.member} stopped ({type(exc).__name__}).", file=sys.stderr)
                failed = True
        if failed:
            raise RuntimeError("one or more approved members failed")
    elif args.owner_only:
        owners = [p for p in configured.values() if p.email == RECIPIENT and p.email_enabled]
        if len(owners) != 1:
            print("No enabled owner profile; no mail.")
            return
        member = owners[0]
        isolated = MemberState(state, member.member, use_existing_ledger=True)
        delivery(isolated, day, "send", args.output, member=member)
    elif args.member:
        if args.member != "all" and args.member not in configured:
            p.error("unknown member")
        selected = configured.values() if args.member == "all" else [configured[args.member]]
        failed = False
        for member in selected:
            print(f"Processing profile {member.member}.", flush=True)
            try:
                isolated = MemberState(state, member.member, use_existing_ledger=member.email == RECIPIENT)
                if args.mode == "collect":
                    collect(isolated, day, member)
                else:
                    output = Path("member-previews") / f"{member.member}.eml" if args.member == "all" else args.output
                    delivery(isolated, day, args.mode, output, require_preview=args.require_preview, member=member)
            except Exception as exc:
                print(f"::error::Profile {member.member} stopped ({type(exc).__name__}).", file=sys.stderr)
                failed = True
        if failed:
            raise RuntimeError("one or more member profiles failed")
    elif any(profile.email == RECIPIENT for profile in configured.values()):
        print("Existing pilot uses its named profile; skip legacy collection and delivery.")
    elif args.mode == "collect":
        collect(state, day)
    else:
        delivery(state, day, args.mode, args.output, require_preview=args.require_preview)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never print remote request URLs, provider errors, message bodies or login details.
        print(f"::error::Digest stopped ({type(exc).__name__}); check configuration and ledger.", file=sys.stderr)
        sys.exit(1)
