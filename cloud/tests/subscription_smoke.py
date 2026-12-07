"""Exercise the existing Django collector entry point offline."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
from datetime import date, datetime, time

if len(sys.argv) == 1:
    for match_mode in ('both', 'any', 'history'):
        subprocess.run([sys.executable, __file__, match_mode], check=True)
    raise SystemExit(0)
mode = sys.argv[1]
assert mode in ('both', 'any', 'history')

root = Path(__file__).resolve().parents[2]
example = json.loads((root / "subscriptions/example.json").read_text())
script = root / "当前脚本" / "scripts" / "prepare_assistant_daily.py"
spec = importlib.util.spec_from_file_location("pilot_collector", script)
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
with tempfile.TemporaryDirectory() as tmp:
    if mode == "history":
        today = date(2026, 12, 3)
        now = datetime.combine(today, time(9), tzinfo=collector.local_zone)
        collector.local_now = lambda: now
        assert collector.lookback_start(date(2024, 2, 29)) == date(2019, 2, 28)
        os.environ["ASSISTANT_DAILY_STATE_DIR"] = tmp
        os.environ["DIGEST_MEMBER_FILTER"] = json.dumps({
            **example, "journals": ["Nature"], "keywords": ["particle collision", "discrete element"],
            "match": "both", "max_papers": 3,
        })
        collector.ensure_django(Path(tmp))
        from digest.ingestion import collection_queries
        from digest.models import Journal, Paper
        from digest.sources import fetch_crossref, fetch_openalex
        j = Journal.objects.get(name="Nature")
        def add(key, day, title, abstract="Experimental evidence"):
            Paper.objects.create(doi=f"10.9999/{key}", identity_key=f"10.9999/{key}", title=title,
                                 journal=j, journal_name=j.name, issns=[j.issn], abstract=abstract,
                                 published_at=day)
        add("leader-sent", date(2022, 6, 1), "Particle collision and discrete element")
        add("second-uncertain", date(2024, 1, 1), "Particle collision", abstract="A discrete element study.")
        add("third-boundary", date(2021, 12, 3), "Particle collision")
        add("fourth-newer", today, "Granular experiments", abstract="A particle collision study.")
        add("fifth-unseen", date(2022, 6, 1), "Granular simulations", abstract="A particle collision study.")
        add("sixth-unseen", date(2022, 1, 1), "Granular impacts", abstract="A particle collision study.")
        add("outside-window", date(2021, 12, 2), "Particle collision and discrete element")
        add("future", date(2026, 12, 5), "Particle collision and discrete element")
        add("unknown", None, "Particle collision and discrete element")
        Path(tmp, "sent-ledger.json").write_text(json.dumps({
            "sent_dois": ["10.9999/leader-sent"], "uncertain_dois": ["10.9999/second-uncertain"],
        }))
        result = collector.run(["--offline-export"])
        packet = json.loads(Path(result["packet_path"]).read_text())
        expected = ["10.9999/third-boundary", "10.9999/fourth-newer", "10.9999/fifth-unseen"]
        assert [item["doi"] for item in packet["items"]] == expected, packet
        # A scheduled run creates a fresh profile. Reset it but keep the same paper fixtures.
        from django.contrib.auth import get_user_model
        get_user_model().objects.get(username="assistant-member").delete()
        # Second issue with unchanged literature: the next unseen row must win.
        ledger_path = Path(tmp, "sent-ledger.json")
        ledger = json.loads(ledger_path.read_text())
        ledger["sent_dois"].extend(expected)
        ledger_path.write_text(json.dumps(ledger))
        collector.local_now = lambda: now.replace(day=4)
        second = collector.run(["--offline-export"])
        next_packet = json.loads(Path(second["packet_path"]).read_text())
        assert [item["doi"] for item in next_packet["items"]] == ["10.9999/sixth-unseen"], next_packet
        collector.local_now = lambda: now
        assert [(journal.name, terms) for journal, terms in collection_queries(historical=True)] == [
            ("Nature", ("discrete element", "particle collision")),
        ]

        class FakeClient:
            def __init__(self):
                self.params = []
            def get_json(self, url, params):
                self.params.append(params)
                return {"message": {"items": []}, "results": []}

        since = now.replace(year=now.year - 5)
        client = FakeClient()
        fetch_crossref(client=client, since=since, until=now, keywords=("particle collision",), historical=True)
        fetch_openalex(client=client, since=since, until=now, keywords=("particle collision",))
        fetch_crossref(client=client, since=since, until=now)
        cr, oa, incremental = [p["filter"] for p in client.params]
        assert "from-pub-date:2021-12-03" in cr and "until-pub-date:2026-12-03" in cr and "index-date" not in cr
        assert "from_publication_date:2021-12-03" in oa and "to_publication_date:2026-12-03" in oa
        assert "from-index-date" in incremental
        print("Five-year window, relevance, deduplication and provider query policy passed.")
        raise SystemExit(0)

    os.environ["ASSISTANT_DAILY_STATE_DIR"] = tmp
    os.environ["DIGEST_MEMBER_FILTER"] = json.dumps({**example, "match": mode, "max_papers": 3})
    collector.ensure_django(Path(tmp))
    from digest.models import Journal, Paper
    now = collector.local_now()
    def add(doi, title, journal):
        j = Journal.objects.get(name=journal)
        Paper.objects.create(doi=doi, identity_key=doi, title=title, journal=j,
                             journal_name=j.name, issns=[j.issn], abstract="Sample evidence",
                             published_at=now.date(), metadata={"publication_precision": "day"})
    add("10.9999/keep", "Particle collision in a controlled test", "Nature")
    add("10.9999/topic-only", "Particle collision but in a different journal", "Cell")
    add("10.9999/journal-only", "Unrelated topic", "Nature")
    result = collector.run(["--offline-export"])
    data = json.loads(Path(result["packet_path"]).read_text())
    expected = {"10.9999/keep"} if mode == "both" else {
        "10.9999/keep", "10.9999/topic-only", "10.9999/journal-only"
    }
    assert {row["doi"] for row in data["items"]} == expected, data
    from digest.ingestion import collection_queries
    queries = collection_queries()
    assert {journal.name for journal, _ in queries if journal is not None} == {
        "Nature", "Science", "Journal of Fluid Mechanics"
    }
    keyword_queries = {phrase for journal, words in queries if journal is None for phrase in words}
    assert keyword_queries == (set(example["keywords"]) if mode == "any" else set())
    print(f"Personal profile mode {mode}: offline collector smoke test passed.")
