"""One-shot pytest producer. Run against 92fa71b only (see README)."""
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

import test_flywheel_e2e as e2e
from flywheel_fixtures import native_run, put


def test_freeze(tmp_path, monkeypatch, capsys):
    out = Path(__file__).resolve().parent
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEMORY_BENCH_BASELINE_DIR", str(tmp_path / "registry"))
    config = tmp_path / "gitconfig"
    config.write_text("[user]\nname = Fixture Maintainer\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    opt = e2e.options(required_metrics=("step:memory:recall.p95_ms", "step:memory:ingest.p95_ms"))
    monkeypatch.setattr(e2e, "options", lambda: opt)

    def run(root, *, rows):
        path = native_run(root, rows=rows[:3])
        steps = e2e.read(path / "records/steps.json")
        steps.append(dict(step_id="s2", operator_kind="memory", inputs={"action": "ingest"}))
        put(path, "records/steps.json", steps)
        results = e2e.read(path / "records/step_results.json")
        results.append(dict(results[0], step_id="s2", step_result_id="s2-1", duration_ms=ingest))
        put(path, "records/step_results.json", results)
        return path

    monkeypatch.setattr(e2e, "native_run", run)
    ingest = 100
    ref = e2e.native_batch(tmp_path / "E0", "ref", latency=100, variant=e2e.SHA)
    baseline = e2e.cli_path(capsys, ["baseline", "promote", "--experiment", ref,
                                    "--force", "--reason", "initial reference"])
    with ZipFile(out / "archives.zip", "x", ZIP_DEFLATED) as archive:
        archive.write(tmp_path / "E0/runs/ref-0/records/deployment_context.json", "context.json")
        for name, latency, ingest in (("mixed", 80, 120), ("inconclusive", 100, 100),
                                      ("improved", 80, 100), ("promoted", 80, 100)):
            batch = e2e.native_batch(tmp_path / name, name, latency=latency, variant="b" * 64)
            args = ["compare", "--candidate", batch, "--against-baseline"]
            if name == "promoted":
                args.extend(["--confirm-of", discovery])
            result = e2e.cli_path(capsys, args)
            doc = e2e.read(result / "compare.json")
            assert doc["total_verdict"] == ("improved" if name == "promoted" else name)
            if name == "improved":
                discovery = result
            if name == "promoted":
                e2e.cli_path(capsys, ["baseline", "promote", "--compare", result,
                                        "--reason", "fresh confirmation"])
                archive.write(baseline, "registry/" + baseline.name)
            for file in sorted(result.rglob("*")):
                if file.is_file():
                    archive.write(file, name + "/" + file.relative_to(result).as_posix())
    with ZipFile(out / "archives.zip") as archive:
        (out / "SHA256SUMS").write_text("".join(
            f"{hashlib.sha256(archive.read(n)).hexdigest()}  {n}\n" for n in archive.namelist()))
