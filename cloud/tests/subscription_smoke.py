"""Exercise the existing Django collector entry point offline."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys

if len(sys.argv) == 1:
    for match_mode in ('both', 'any'):
        subprocess.run([sys.executable, __file__, match_mode], check=True)
    raise SystemExit(0)
mode = sys.argv[1]
assert mode in ('both', 'any')

root = Path(__file__).resolve().parents[2]
example = json.loads((root / "subscriptions/example.json").read_text())
script = root / "当前脚本" / "scripts" / "prepare_assistant_daily.py"
spec = importlib.util.spec_from_file_location("pilot_collector", script)
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)
with tempfile.TemporaryDirectory() as tmp:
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
