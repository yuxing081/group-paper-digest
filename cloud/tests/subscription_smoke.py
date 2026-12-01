"""Exercise the existing Django collector entry point offline."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile

root = Path(__file__).resolve().parents[2]
example = json.loads((root / "subscriptions/example.json").read_text())
script = root / "当前脚本" / "scripts" / "prepare_assistant_daily.py"
spec = importlib.util.spec_from_file_location("pilot_collector", script)
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
with tempfile.TemporaryDirectory() as tmp:
    os.environ["ASSISTANT_DAILY_STATE_DIR"] = tmp
    os.environ["DIGEST_MEMBER_FILTER"] = json.dumps({**example, "match": "both", "max_papers": 1})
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
    assert [row["doi"] for row in data["items"]] == ["10.9999/keep"], data
    from digest.ingestion import collection_queries
    assert {journal.name for journal, _ in collection_queries()} == {
        "Nature", "Science", "Journal of Fluid Mechanics"
    }
    print("Personal profile offline collector smoke test passed.")
