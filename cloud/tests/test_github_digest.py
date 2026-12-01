import copy
from email import policy
from email.parser import BytesParser
import importlib.util
import os
from pathlib import Path
import smtplib
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from cloud import github_digest as runner

DAY = "2026-12-01"
DOI = "10.1234/example"
ZH = "研究使用受控的实验条件考察颗粒接触过程中测得的作用力，并对不同条件下的变化进行了比较。" * 4
PACKET = {"kind": "assistant_daily_packet", "date": DAY, "status": "ready", "items": [
    {"doi": DOI, "title": "Synthetic test", "abstract": "A fixture, not a paper.",
     "publication_label": DAY, "match_reason": "颗粒动力学", "journal": "Test journal"}]}
SUM = {"packet_sha": "packet", "date": DAY, "items": [{"doi": DOI, "summary_zh": ZH}]}
ENV = dict(SMTP_HOST="example.invalid", SMTP_PORT="587", SMTP_USER="test",
           SMTP_PASSWORD="fixture", SMTP_FROM="test@example.invalid")


class State:
    def __init__(self):
        self.data = {f"packets/{DAY}.json": (PACKET, "packet"),
                     f"summaries/{DAY}.json": (SUM, "summary"),
                     "delivery-ledger.json": ({"batches": {}}, "ledger")}
        self.calls = []

    def get(self, path):
        return copy.deepcopy(self.data.get(path, (None, None)))

    def put(self, path, value, sha=None):
        if self.get(path)[1] != sha:
            raise RuntimeError("stale")
        self.calls.append(copy.deepcopy(value))
        ver = str(len(self.calls))
        self.data[path] = (copy.deepcopy(value), ver)
        return ver


class Bridge(unittest.TestCase):
    def test_preview_no_smtp_or_receipt(self):
        state = State()
        with tempfile.TemporaryDirectory() as td, patch.object(runner.smtplib, "SMTP") as smtp:
            dest = Path(td) / "a.eml"
            runner.delivery(state, DAY, "preview", dest)
            mail = BytesParser(policy=policy.default).parsebytes(dest.read_bytes())
            self.assertEqual(mail["To"], runner.RECIPIENT)
            self.assertIn(ZH, mail.get_body().get_content())
            self.assertIn("英文摘要", mail.get_body().get_content())
            smtp.assert_not_called()
            self.assertEqual(state.calls, [])

    def test_summary_must_match_immutable_packet_and_all_dois(self):
        for wrong in [{"packet_sha": "old"}, {"items": []},
                      {"items": [{"doi": DOI, "summary_zh": "过短"}]}]:
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                runner.summaries({**SUM, **wrong}, "packet", DAY, {DOI})

    def test_absent_response_means_no_send(self):
        state = State()
        del state.data[f"summaries/{DAY}.json"]
        with patch.object(runner.smtplib, "SMTP") as smtp:
            runner.delivery(state, DAY, "send", Path("unused"))
            smtp.assert_not_called()

    def mail(self, state, outcome=None):
        with patch.dict(os.environ, ENV), patch.object(runner.smtplib, "SMTP") as smtp:
            server = smtp.return_value
            server.send_message.side_effect = outcome
            server.send_message.return_value = {}
            runner.delivery(state, DAY, "send", Path("unused"))
            return server.send_message.call_count

    def test_reserves_before_send_then_never_repeats(self):
        state = State()
        def check(*_a, **kwargs):
            self.assertEqual(kwargs["to_addrs"], [runner.RECIPIENT])
            self.assertEqual(state.calls[-1]["batches"][DAY]["status"], "sending")
            return {}
        self.assertEqual(self.mail(state, check), 1)
        self.assertEqual(state.calls[-1]["batches"][DAY]["status"], "sent")
        self.assertEqual(self.mail(state), 0)

    def test_ambiguous_delivery_is_not_retried(self):
        state = State()
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            self.mail(state, smtplib.SMTPServerDisconnected())
        self.assertEqual(state.calls[-1]["batches"][DAY]["status"], "uncertain")
        self.assertEqual(self.mail(state), 0)

    def test_failed_lease_never_sends(self):
        state = State()
        with patch.dict(os.environ, ENV), patch.object(runner.smtplib, "SMTP") as smtp:
            with patch.object(state, "put", side_effect=OSError), self.assertRaises(OSError):
                runner.delivery(state, DAY, "send", Path("unused"))
            smtp.return_value.send_message.assert_not_called()

    def test_doi_blocked_across_runs(self):
        state = State()
        state.data["delivery-ledger.json"] = ({"batches": {
            "2026-11-30": {"status": "uncertain", "dois": [DOI]}}}, "other")
        self.assertEqual(self.mail(state), 0)

    def test_provider_selection_never_paginate_anonymous_openalex(self):
        self.assertEqual(runner.active_providers({"OPENALEX_API_KEY": " "}), ["crossref"])
        self.assertEqual(runner.active_providers({"OPENALEX_API_KEY": "fixture"}),
                         ["crossref", "openalex"])

    def test_manual_preview_requires_real_render(self):
        for path in (f"packets/{DAY}.json", f"summaries/{DAY}.json"):
            state = State()
            del state.data[path]
            with self.assertRaisesRegex(RuntimeError, "could not be rendered"):
                runner.delivery(state, DAY, "preview", Path("unused"), require_preview=True)

    def test_coverage(self):
        self.assertTrue(runner.coverage_counts({"partial_sources": 9})["incomplete_or_failed"])
        self.assertFalse(runner.coverage_counts({"created": 0, "failed_sources": 0})["incomplete_or_failed"])


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, runner.ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Collector(unittest.TestCase):
    def test_four_days_one_per_topic(self):
        mod = load("collector", "当前脚本/scripts/prepare_assistant_daily.py")
        rows = [{"paper": SimpleNamespace(pk=i), "reasons": [a["name"]]}
                for i, a in enumerate(mod.directions)]
        totals = [0] * 4
        for i in range(4):
            with patch.dict(os.environ, {"DIGEST_DIRECTION_START": str(i)}):
                for r in mod.balanced_records(rows):
                    totals[r["paper"].pk] += 1
        self.assertEqual(totals, [3, 3, 3, 3])

    def test_exact_first_of_month_survives_coarse_reindex(self):
        mod = load("dates", "当前脚本/digest/publication_dates.py")
        first = mod.date_evidence([2026, 11, 1], field="published-online")
        coarse = mod.date_evidence([2026, 11], field="issued")
        merged = mod.merge_publication_dates({"crossref": first}, {"crossref": coarse})
        self.assertEqual(mod.effective_date(None, {"publication_dates": merged}).isoformat(), "2026-11-01")


class PersonalSubscriptions(unittest.TestCase):
    def profile(self, member, email, **extra):
        from cloud.subscriptions import parse_subscription
        return parse_subscription(member, {
            "email": email, "keywords": ["particle collision"], "journals": ["Nature"],
            "exclude_keywords": [], "match": "any", "max_papers": 2,
            "email_enabled": True, **extra,
        })

    def namespace(self, store, p):
        state = runner.MemberState(store, p.member)
        state.put(f"packets/{DAY}.json", {**PACKET, "subscription_sha": p.fingerprint})
        state.put(f"summaries/{DAY}.json", {**SUM, "packet_sha": state.get(f"packets/{DAY}.json")[1]})
        state.put("delivery-ledger.json", {"batches": {}})
        return state

    def test_doi_shown_once_as_clickable_text_and_html_escaped(self):
        doi = "10.1234/a?b#c"
        rows = {doi: {**PACKET["items"][0], "title": "<script>"}}
        msg = runner.message(rows, {doi: "<中文正文>"}, DAY, "test@example.invalid")
        html = msg.get_body(preferencelist=("html",)).get_content()
        plain = msg.get_body(preferencelist=("plain",)).get_content()
        expected = "https://doi.org/10.1234/a%3Fb%23c"
        self.assertIn(f'href="{expected}">{doi}</a>', html)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;中文正文&gt;", html)
        self.assertEqual(plain.count(expected), 1)

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            self.profile("abc", "first@example.invalid", match="both", journals=[])
        with self.assertRaises(ValueError):
            self.profile("../x", "first@example.invalid")
        with self.assertRaises(ValueError):
            self.profile("abc", "first@example.invalid\nCc: alternate@example.invalid")

    def test_member_allowlist_and_dedup_are_isolated(self):
        a = self.profile("alice", "alice@example.invalid")
        b = self.profile("bruce", "bruce@example.invalid")
        store = State()
        x, y = self.namespace(store, a), self.namespace(store, b)
        approval = '{"alice":"alice@example.invalid","bruce":"bruce@example.invalid"}'
        with patch.dict(os.environ, {**ENV, "DIGEST_APPROVED_RECIPIENTS": approval}), \
             patch.object(runner.smtplib, "SMTP") as smtp:
            smtp.return_value.send_message.return_value = {}
            for state, p in ((x, a), (x, a), (y, b)):
                runner.delivery(state, DAY, "send", Path("unused"), member=p)
            self.assertEqual([v.kwargs["to_addrs"] for v in smtp.return_value.send_message.call_args_list],
                             [[a.email], [b.email]])
        self.assertEqual(store.get("delivery-ledger.json")[0], {"batches": {}})

    def test_profile_edit_opt_out_or_absent_approval_prevents_send(self):
        a = self.profile("alice", "alice@example.invalid")
        state = self.namespace(State(), a)
        for p, approved in ((a, "{}"),
                            (self.profile("alice", a.email, email_enabled=False), '{"alice":"alice@example.invalid"}'),
                            (self.profile("alice", a.email, keywords=["thermal storage"]), '{"alice":"alice@example.invalid"}')):
            with patch.dict(os.environ, {**ENV, "DIGEST_APPROVED_RECIPIENTS": approved}), \
                 patch.object(runner.smtplib, "SMTP") as smtp:
                runner.delivery(state, DAY, "send", Path("unused"), member=p)
                smtp.assert_not_called()
        self.assertEqual(state.get("delivery-ledger.json")[0], {"batches": {}})

    def test_existing_owner_profile_reuses_history_and_never_resends(self):
        p = self.profile("test", runner.RECIPIENT)
        store = State()
        store.data["delivery-ledger.json"] = ({"batches": {
            "2026-11-30": {"status": "sent", "dois": [DOI]}}}, "old")
        state = runner.MemberState(store, p.member, use_existing_ledger=True)
        state.put(f"packets/{DAY}.json", {**PACKET, "subscription_sha": p.fingerprint})
        state.put(f"summaries/{DAY}.json", {**SUM, "packet_sha": state.get(f"packets/{DAY}.json")[1]})
        with patch.dict(os.environ, ENV), patch.object(runner.smtplib, "SMTP") as smtp:
            runner.delivery(state, DAY, "send", Path("unused"), member=p)
            smtp.assert_not_called()
        self.assertEqual(store.get("delivery-ledger.json")[1], "old")
        self.assertEqual(store.get("members/test/delivery-ledger.json"), (None, None))

    def test_scheduled_owner_entrypoint_never_sends_to_other_profiles(self):
        owner = self.profile("test", runner.RECIPIENT)
        other = self.profile("other", "other@example.invalid")
        with patch.object(runner, "load_subscriptions", return_value={"test": owner, "other": other}), \
             patch.object(runner, "State", return_value=State()), patch.object(runner, "delivery") as send, \
             patch("sys.argv", ["github_digest.py", "send", "--owner-only"]):
            runner.main()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.kwargs["member"], owner)
        self.assertTrue(send.call_args.args[0].use_existing_ledger)

    def test_onboarding_checks_approval_revocation_and_empty_packet(self):
        from datetime import date
        owner = self.profile("test", runner.RECIPIENT)
        first = self.profile("first", "first@example.invalid")
        other = self.profile("other", "other@example.invalid")
        empty = self.profile("empty", "empty@example.invalid")
        revoked = self.profile("revoked", "revoked@example.invalid")
        store = State()
        for p in (first, other, revoked):
            self.namespace(store, p)
        runner.MemberState(store, empty.member).put(f"packets/{DAY}.json", {**PACKET,
            "status": "empty", "items": [], "subscription_sha": empty.fingerprint})
        approval = '{"first":"first@example.invalid","empty":"empty@example.invalid","revoked":"revoked@example.invalid","test":"' + owner.email + '"}'
        with patch.object(runner, "datetime") as now, patch.object(runner, "delivery") as send, \
             patch.object(store, "still_authorized", side_effect=lambda p: p != revoked, create=True):
            now.now.return_value.date.return_value = date.fromisoformat(DAY)
            runner.onboard(store, DAY, [owner, first, other, empty, revoked], approval, timeout=0)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.kwargs["member"], first)

    def test_added_profiles_only_accept_direct_json_paths(self):
        diff = "subscriptions/members/good.json\0subscriptions/members/nested/ignore.json\0subscriptions/members/.gitkeep\0"
        with patch.object(runner.subprocess, "run", return_value=SimpleNamespace(stdout=diff)) as call:
            self.assertEqual(runner.added_members("1" * 40, "2" * 40), {"good"})
        self.assertIn("--diff-filter=A", call.call_args.args[0])


    def test_existing_profile_cannot_block_new_onboarding_collection(self):
        profiles = {name: self.profile(name, f"{name}@example.invalid")
                    for name in ("exists", "first", "second", "unapproved")}
        approvals = '{"exists":"exists@example.invalid","first":"first@example.invalid","second":"second@example.invalid"}'
        with patch.object(runner, "added_members", return_value={"first", "second", "unapproved"}):
            selected = runner.onboarding_profiles(profiles, "before", "after", approvals)
        attempts = []
        def fake_collect(_state, _day, profile):
            attempts.append(profile.member)
            if profile.member != "second":
                raise RuntimeError("provider incomplete")
        with patch.object(runner, "collect", side_effect=fake_collect):
            runner.collect_onboarding(State(), DAY, selected)
        self.assertEqual(attempts, ["first", "second"])
