"""Read-only compatibility checks for the pre-migration CLI artifacts."""
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from memory_bench_platform.flywheel.baseline import load_baseline
from memory_bench_platform.flywheel.compare import recompute_comparison
from memory_bench_platform.flywheel.schema import canonical_json, validate_document
from test_flywheel_e2e import PRIVATE


FIXTURES = Path(__file__).parent / "fixtures/flywheel_phase1"


def test_relocated_phase1_comparisons(tmp_path, monkeypatch):
    root = tmp_path / "copy"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_BENCH_BASELINE_DIR", str(tmp_path / "absent"))
    with ZipFile(FIXTURES / "archives.zip") as archive:
        checks = (FIXTURES / "SHA256SUMS").read_text().splitlines()
        assert checks == [
            f"{hashlib.sha256(archive.read(name)).hexdigest()}  {name}"
            for name in archive.namelist()
        ]
        archive.extractall(root)
    schemas = set()
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text()
        assert not any(secret in text for secret in PRIVATE)
        if path.suffix == ".json":
            doc = json.loads(text)
            kind = doc["schema"].split("/")[0]
            if kind != "comparison-groups":
                validate_document(doc, kind + ".schema.json")
                schemas.add(kind)
    assert schemas == {"deployment-context", "metric-snapshot", "findings", "baseline", "compare-result"}
    for case in ("improved", "mixed", "inconclusive", "promoted"):
        result = recompute_comparison(root / case)
        assert result["total_verdict"] == ("improved" if case == "promoted" else case)
        assert (canonical_json(result) + "\n").encode() == (root / case / "compare.json").read_bytes()
    key = result["combinations"]["combo"]["baseline_key"]
    baseline = load_baseline(root / "registry", key)
    assert baseline["current"]["source_run_ids"] == ["promoted-0", "promoted-1", "promoted-2"]
    snapshot = next((root / "promoted/inputs/candidate").glob("*.json"))
    data = json.loads(snapshot.read_text())
    data["quality"]["primary_score"] = 0.0
    snapshot.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        recompute_comparison(root / "promoted")
