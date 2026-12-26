from pathlib import Path

import yaml
from skills.benchmarks.longmemeval.scripts.build_tasks import build_cases
from skills.benchmarks.longmemeval.scripts.build_scenario import build_scenario
from skills.benchmarks.longmemeval.scripts.validate import validate


def test_locomo_requires_multi_turn_history():
    manifest = yaml.safe_load(
        Path("skills/benchmarks/locomo/manifest.yaml").read_text(encoding="utf-8")
    )
    assert manifest["execution"]["mode"] == "multi_turn"
    assert manifest["requirements"]["history"] == {"multi_turn": True, "stateful_session": True}
    assert manifest["entry"]["scenario_builder"] == "scripts/build_scenario.py"
    assert manifest["version_policy"]["default_selection"] == "latest_official_release_tag"
    assert manifest["version_policy"]["targets"][0]["name"] == "locomo-benchmark"
    assert manifest["version_policy"]["targets"][0]["version_source"] == "upstream_release_tag"
    assert manifest["version_policy"]["targets"][0]["upstream"] == "https://github.com/snap-research/locomo"
    assert manifest["execution"]["entrypoints"]["locomo_test_remote"]["external_runner"].endswith(
        "tooling/test_entrypoints/run_locomo_test_remote.sh"
    )


def test_production_http_replay_manifest_declares_raw_protocol_runner():
    manifest = yaml.safe_load(
        Path("skills/benchmarks/production-http-replay/manifest.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["dataset"]["requires_data_path"] is True
    assert (
        manifest["execution"]["entrypoints"]["replay"]["external_runner"]
        == "scripts/run_replay.py"
    )
    assert manifest["requirements"]["memory"]["actions"] == [
        "ingest",
        "status",
        "recall",
    ]
    assert manifest["requirements"]["memory"]["raw_request_protocols"] == [
        "openmem-v1"
    ]


def test_longmemeval_manifest_declares_scenario_builder():
    manifest = yaml.safe_load(
        Path("skills/benchmarks/longmemeval/manifest.yaml").read_text(encoding="utf-8")
    )
    assert manifest["entry"]["case_builder"] == "scripts/build_tasks.py"
    assert manifest["entry"]["scenario_builder"] == "scripts/build_scenario.py"
    assert manifest["version_policy"]["default_selection"] == "latest_official_release_tag"
    assert manifest["version_policy"]["targets"][0]["name"] == "longmemeval-benchmark"
    assert manifest["version_policy"]["targets"][0]["version_source"] == "upstream_release_tag"
    assert manifest["version_policy"]["targets"][0]["upstream"] == "https://github.com/xiaowu0162/LongMemEval"


def test_longmemeval_builder_uses_case_source_shape():
    payload = build_cases()
    assert "cases" in payload
    assert "steps" in payload
    assert "execution_spec" in payload


def test_longmemeval_scenario_builder_uses_runtime_independent_shape():
    payload = build_scenario(
        Path("skills/benchmarks/longmemeval/tests/golden/source_sample.json")
    )
    assert payload["source_kind"] == "benchmark_scenario"
    assert payload["benchmark_id"] == "longmemeval"
    assert len(payload["samples"]) == 1


def test_longmemeval_validator_reports_missing_source_when_no_path():
    payload = validate(None)
    assert payload["status"] == "missing_source"


def test_ovtest_memory_manifest_declares_case_builder():
    manifest = yaml.safe_load(
        Path("skills/benchmarks/ovtest-memory/manifest.yaml").read_text(encoding="utf-8")
    )
    assert manifest["entry"]["case_builder"] == "scripts/build_tasks.py"
    assert manifest["version_policy"]["default_selection"] == "latest_official_release_tag"
    assert manifest["version_policy"]["targets"][0]["name"] == "openviking"
    assert manifest["version_policy"]["targets"][0]["version_source"] == "upstream_release_tag"
    assert manifest["version_policy"]["targets"][0]["upstream"] == "https://github.com/volcengine/OpenViking"


def test_ovtest_health_manifest_declares_case_builder():
    manifest = yaml.safe_load(
        Path("skills/benchmarks/ovtest-health/manifest.yaml").read_text(encoding="utf-8")
    )
    assert manifest["entry"]["case_builder"] == "scripts/build_tasks.py"
    assert manifest["version_policy"]["default_selection"] == "latest_official_release_tag"
    assert manifest["version_policy"]["targets"][0]["name"] == "openviking"
    assert manifest["version_policy"]["targets"][0]["version_source"] == "upstream_release_tag"
    assert manifest["version_policy"]["targets"][0]["upstream"] == "https://github.com/volcengine/OpenViking"


def test_ovtest_admin_memory_manifest_declares_case_builder():
    manifest = yaml.safe_load(
        Path("skills/benchmarks/ovtest-admin-memory/manifest.yaml").read_text(encoding="utf-8")
    )
    assert manifest["entry"]["case_builder"] == "scripts/build_tasks.py"
    assert manifest["version_policy"]["default_selection"] == "latest_official_release_tag"
    assert manifest["version_policy"]["targets"][0]["name"] == "openviking"
    assert manifest["version_policy"]["targets"][0]["version_source"] == "upstream_release_tag"
    assert manifest["version_policy"]["targets"][0]["upstream"] == "https://github.com/volcengine/OpenViking"
