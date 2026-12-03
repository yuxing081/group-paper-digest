import copy
from datetime import datetime
from types import SimpleNamespace
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import smtplib
import unittest
from unittest.mock import Mock, patch

from cloud import github_top_journals as edition

DAY = "2026-12-03"
DOIS = {"Nature": "10.1038/s41586-026-00000-a", "Science": "10.1126/science.algorithm",
        "Cell": "10.1016/j.cell.2026.01.111"}
SHA = "a" * 40
SUMMARY = "该工作围绕一个明确的问题构建了对照与比较框架，摘要报告了观察到的现象以及主要证据，同时保留了不能由现有信息确认的细节。"
RECIPIENT = "first@example.invalid"
OTHER = "second@example.invalid"
FIRST = SimpleNamespace(member="first", email=RECIPIENT, email_enabled=True)
SECOND = SimpleNamespace(member="second", email=OTHER, email_enabled=True)
OWNER = SimpleNamespace(member="owner", email=edition.RECIPIENT, email_enabled=True)
DISABLED = SimpleNamespace(member="disabled", email="disabled@example.invalid", email_enabled=False)
ENV = dict(SMTP_HOST="example.invalid", SMTP_PORT="465", SMTP_USER="tester",
           SMTP_PASSWORD="fixture", SMTP_FROM="sender@example.invalid")


def record(journal, doi=None, day=DAY, **updates):
    return {"doi": "https://doi.org/" + (doi or DOIS[journal]), "title": "Fixture for tests only",
            "publication_date": day, "type": "article", "is_retracted": False,
            "is_paratext": False, "primary_location": {"source": {
                "type": "journal", "issn": [edition.JOURNALS[journal][0][1]]}},
            "abstract_inverted_index": {
                "Example": [0], "only": [1], "evidence": [2],
                "fixture": list(range(3, 40))}, **updates}


def packet_ready(journal="Nature"):
    return {"kind": "assistant_top_journals_packet", "date": DAY, "status": "ready",
            "items": [edition.candidate(record(journal), journal, DAY)]}


def explained(doi=DOIS["Nature"]):
    return {"date": DAY, "packet_sha": SHA,
            "items": [{"doi": doi, **{k: SUMMARY for k in edition.FIELDS}}]}


class MemoryState:
    def __init__(self, ready=False):
        self.data = {}
        self.writes = []
        self.still_authorized = Mock(return_value=True)
        if ready:
            self.data.update({f"{edition.PREFIX}packets/{DAY}.json": (packet_ready(), SHA),
                              f"{edition.PREFIX}summaries/{DAY}.json": (explained(), "b" * 40)})

    def get(self, path):
        return copy.deepcopy(self.data.get(path, (None, None)))

    def put(self, path, content, sha=None):
        if self.get(path)[1] != sha:
            raise RuntimeError("state changed")
        self.writes.append((path, copy.deepcopy(content)))
        ver = str(len(self.writes))
        self.data[path] = (copy.deepcopy(content), ver)
        return ver


class TopJournals(unittest.TestCase):
    def test_flagship_filter_and_recent_research_evidence(self):
        self.assertTrue(edition.candidate(record("Cell"), "Cell", DAY))
        self.assertIsNone(edition.candidate(record("Nature", doi=DOIS["Nature"].replace("41586", "41467")), "Nature", DAY))
        self.assertIsNone(edition.candidate(record("Nature", title="Author Correction: A paper"), "Nature", DAY))
        self.assertIsNone(edition.candidate(record("Nature", is_retracted=True), "Nature", DAY))
        self.assertIsNone(edition.candidate(record("Science", type="review"), "Science", DAY))
        self.assertIsNone(edition.candidate(record("Cell", abstract_inverted_index=None), "Cell", DAY))
        self.assertIsNone(edition.candidate(record("Cell", day="2026-12-04"), "Cell", DAY))
        self.assertIsNone(edition.candidate(record("Cell", day="2026-11-26"), "Cell", DAY))
        other_source = {"source": {"type": "journal", "issn": ["2041-1723"]}}
        self.assertIsNone(edition.candidate(record("Nature", primary_location=other_source), "Nature", DAY))
        review = copy.deepcopy(record("Nature")["primary_location"])
        review["raw_type"] = "Review Article"
        self.assertIsNone(edition.candidate(record("Nature", primary_location=review), "Nature", DAY))

    def test_select_balanced_deterministic_caps_and_immutability(self):
        state = MemoryState()
        def feed(journal, day, key):
            return ([record(journal, day="2026-12-01"), record(journal)], False)
        with patch.object(edition, "fetch_works", side_effect=feed) as fetch:
            edition.collect(state, DAY, "fixture")
            edition.collect(state, DAY, "fixture")
        rows = state.writes[0][1]["items"]
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(len(state.writes), 1)
        self.assertEqual({x["journal"] for x in rows}, set(edition.JOURNALS))
        self.assertTrue(all(x["publication_date"] == DAY for x in rows))

    def test_cli_routes_collect_preview_send_and_does_not_eagerly_access_state(self):
        fake = MemoryState()
        with patch.object(edition, "State", return_value=fake) as state, \
             patch.object(edition, "approved_profiles", return_value=[]) as local, \
             patch.object(edition, "collect") as collect, patch.object(edition, "delivery") as delivery:
            edition.main(["validate"])
            state.assert_not_called()
            edition.main(["preview", "--output", "fixture.eml"])
            self.assertEqual(delivery.call_args.kwargs["output"], Path("fixture.eml"))
            edition.main(["collect"])
            self.assertIs(collect.call_args.args[0], fake)
            local.return_value = [FIRST]
            edition.main(["send"])
            self.assertIsNone(delivery.call_args.kwargs["output"])

    def test_api_targets_exact_primary_issns_and_uses_bounded_query(self):
        from io import BytesIO
        from urllib.parse import parse_qs, urlparse
        payload = BytesIO(b'{"results":[],"meta":{"count":0}}')
        with patch.object(edition, "urlopen", return_value=payload) as http:
            self.assertEqual(edition.fetch_works("Science", DAY, "fixture"), ([], False))
        u = urlparse(http.call_args.args[0].full_url)
        q = parse_qs(u.query)
        self.assertEqual(u.hostname, "api.openalex.org")
        self.assertIn("primary_location.source.issn:0036-8075|1095-9203", q["filter"][0])
        self.assertIn("from_publication_date:2026-11-27", q["filter"][0])
        self.assertEqual(q["per_page"], ["100"])

    def test_provider_failure_does_not_masquerade_as_empty(self):
        state = MemoryState()
        with patch.object(edition, "fetch_works", side_effect=OSError):
            with self.assertRaises(RuntimeError):
                edition.collect(state, DAY, "fixture")
        self.assertEqual(state.writes, [])

    def test_roster_includes_enabled_owner_and_approved_members_only(self):
        profiles = {p.member: p for p in (OWNER, FIRST, SECOND, DISABLED)}
        yes = json.dumps({FIRST.member: FIRST.email, DISABLED.member: DISABLED.email})
        with patch.object(edition, "load_subscriptions", return_value=profiles), \
             patch.object(edition, "versioned_approvals", return_value=yes) as approvals:
            self.assertEqual(edition.approved_profiles(), [OWNER, FIRST])
            approvals.return_value = '{"first":"first@example.invalid","first":"second@example.invalid"}'
            with self.assertRaises(ValueError):
                edition.approved_profiles()

    def test_wrong_packet_sha_and_missing_sections_fail(self):
        state = MemoryState(ready=True)
        data = explained()
        data["packet_sha"] = "c" * 40
        with self.assertRaises(ValueError):
            edition.explanations(data, SHA, DAY, {DOIS["Nature"]})
        data = explained()
        del data["items"][0]["methods_zh"]
        with self.assertRaises(ValueError):
            edition.explanations(data, SHA, DAY, {DOIS["Nature"]})

    def test_preview_does_not_call_smtp_or_touch_ledger(self):
        state = MemoryState(ready=True)
        output = Mock(spec=Path)
        with patch.object(edition.smtplib, "SMTP_SSL") as smtp:
            edition.delivery(state, DAY, output=output)
            (raw,) = output.write_bytes.call_args.args
            mail = BytesParser(policy=policy.default).parsebytes(raw)
        self.assertEqual(state.writes, [])
        smtp.assert_not_called()
        self.assertIn("Nature / Science / Cell", mail["Subject"])
        self.assertEqual(mail["To"], "recipient@example.invalid")
        self.assertIn(f"https://doi.org/{DOIS['Nature']}", mail.get_body(("plain",)).get_content())
        self.assertIn("结果与结论", mail.get_body(("html",)).get_content())

    def test_no_smtp_without_summary_or_matching_live_approval(self):
        state = MemoryState(ready=True)
        del state.data[f"{edition.PREFIX}summaries/{DAY}.json"]
        with patch.object(edition.smtplib, "SMTP_SSL") as smtp, patch.object(edition, "approved_profiles") as check:
            edition.delivery(state, DAY)
        check.assert_not_called()
        smtp.assert_not_called()
        state = MemoryState(ready=True)
        state.still_authorized.return_value = False
        with patch.object(edition, "approved_profiles", return_value=[FIRST]), \
             patch.object(edition, "datetime") as clock, patch.object(edition.smtplib, "SMTP_SSL") as smtp:
            clock.now.return_value = datetime.fromisoformat(DAY)
            edition.delivery(state, DAY)
        smtp.assert_not_called()
        state.still_authorized.assert_called_once_with(FIRST, allow_owner=True)
        self.assertEqual(state.writes, [])

    def test_lease_private_individual_deliveries_and_dedup(self):
        state = MemoryState(ready=True)
        with patch.dict(os.environ, ENV), patch.object(edition, "datetime") as clock, \
             patch.object(edition, "approved_profiles", return_value=[FIRST, SECOND]), \
             patch.object(edition.smtplib, "SMTP_SSL") as smtp:
            clock.now.return_value = datetime.fromisoformat(DAY)
            smtp.return_value.send_message.return_value = {}
            edition.delivery(state, DAY)
            edition.delivery(state, DAY)
        calls = smtp.return_value.send_message.call_args_list
        self.assertEqual(len(calls), 2)
        for call, recipient in zip(calls, sorted((RECIPIENT, OTHER))):
            self.assertEqual(call.kwargs["to_addrs"], [recipient])
            self.assertEqual(call.args[0]["To"], recipient)
            self.assertIsNone(call.args[0]["Cc"])
        ledger, _ = edition.ledger_snapshot(state)
        self.assertTrue(all(x[DAY]["status"] == "sent" for x in ledger["by_recipient"].values()))
        self.assertNotIn(RECIPIENT, json.dumps(ledger))

    def test_revocation_after_smtp_login_prevents_lease_and_send(self):
        state = MemoryState(ready=True)
        state.still_authorized.side_effect = [True, False]
        rows = edition.rows_by_doi(packet_ready(), DAY)
        zh = edition.explanations(explained(), SHA, DAY, rows)
        with patch.dict(os.environ, ENV), patch.object(edition.smtplib, "SMTP_SSL") as smtp:
            self.assertFalse(edition.deliver_one(state, DAY, rows, zh, SHA, "b" * 40, FIRST))
        smtp.return_value.login.assert_called_once()
        smtp.return_value.send_message.assert_not_called()
        self.assertEqual(state.writes, [])

    def test_uncertain_is_not_resent_and_lease_conflict_stops_smtp(self):
        state = MemoryState(ready=True)
        psha, ssha = SHA, "b" * 40
        rows = edition.rows_by_doi(packet_ready(), DAY)
        zh = edition.explanations(explained(), SHA, DAY, rows)
        with patch.dict(os.environ, ENV), patch.object(edition.smtplib, "SMTP_SSL") as smtp:
            smtp.return_value.send_message.side_effect = smtplib.SMTPServerDisconnected
            with self.assertRaises(RuntimeError):
                edition.deliver_one(state, DAY, rows, zh, psha, ssha, FIRST)
            self.assertFalse(edition.deliver_one(state, DAY, rows, zh, psha, ssha, FIRST))
            with self.assertRaises(RuntimeError):
                edition.deliver_one(MemoryStateWithConflict(), DAY, rows, zh, psha, ssha, FIRST)
        smtp.return_value.send_message.assert_called_once()
        ledger, _ = edition.ledger_snapshot(state)
        self.assertEqual(next(iter(ledger["by_recipient"].values()))[DAY]["status"], "uncertain")


class MemoryStateWithConflict(MemoryState):
    def put(self, path, content, sha=None):
        raise RuntimeError("confirmed lease conflict")


if __name__ == "__main__":
    unittest.main()
