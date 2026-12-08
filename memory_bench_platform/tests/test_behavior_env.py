import json
from copy import deepcopy

import pytest
import yaml

from memory_bench_platform.deployment_context import adapter_env_digest
from memory_bench_platform.deployment_run import run_deployment
from memory_bench_platform.flywheel.compare import _comparability
from memory_bench_platform.flywheel.snapshot import build_snapshot
from memory_bench_platform.loader import load_memory_skill
from memory_bench_platform.paths import SKILLS_ROOT
from flywheel_fixtures import native_run
from test_deployment_config import fixture_config
from test_deployment_context import native_protocol
from test_deployment_lifecycle import RecordingDocker, deploy
from test_deployment_run import _successful_native

BUDGET = "OGMEM_COMPOSE_TOKEN_BUDGET"


@pytest.mark.parametrize("name", ["private", "1ABC", "A"*65, "API_KEY", "X_TOKEN", "SECRET",
                                  "PASSWORD", "URL", "ENDPOINT", "ACCOUNT", "A-B"])
def test_private_or_malformed_names_fail(name):
    manifest = load_memory_skill(SKILLS_ROOT, "ogmemory")
    with pytest.raises(ValueError):
        type(manifest).model_validate(manifest.model_dump() | {"behavior_env": [name]})


def test_budget_is_hashed_from_child_environment(tmp_path, monkeypatch):
    path, raw = fixture_config(tmp_path)
    raw["combinations"] = raw["combinations"][:1]
    raw["combinations"][0]["memory_integration"] = "backend_direct"
    raw["memories"]["mem0"]["skill"] = "ogmemory"
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    contexts = []
    def invoke(argv, *, env, cwd):
        run = cwd / "runs" / argv[argv.index("--run-id") + 1]
        context = json.loads((run / "records/deployment_context.json").read_text())
        names = load_memory_skill(SKILLS_ROOT, "ogmemory").behavior_env
        assert BUDGET in names
        assert context["config_hashes"]["memory/adapter-env"] == adapter_env_digest(names, env)
        assert "never-export" not in json.dumps(context)
        assert not any(k.startswith("agent_") and k.endswith("/adapter-env") for k in context["config_hashes"])
        contexts.append(context)
        return _successful_native(argv, env=env, cwd=cwd)
    monkeypatch.setenv("OGMEM_API_KEY", "never-export")
    monkeypatch.delenv(BUDGET, raising=False)
    for value in (None, "128000", "64000"):
        if value:
            monkeypatch.setenv(BUDGET, value)
        assert run_deployment("suite", tmp_path, None, docker, invoke) == 0
    assert len({c["config_hashes"]["memory/adapter-env"] for c in contexts}) == 3
    assert native_protocol(contexts[1]) == native_protocol(contexts[2])
    assert contexts[1]["declared_policy_sha256"] == contexts[2]["declared_policy_sha256"]
    a = build_snapshot(native_run(tmp_path))
    b = deepcopy(a)
    for snapshot, ctx in zip([a,b], contexts[1:]):
        snapshot["fingerprint"]["variant"]["config_hashes"] = ctx["config_hashes"]
    reasons, diffs = _comparability([a], [b])
    assert not reasons and len(diffs) == 1
    b["fingerprint"]["variant"]["config_hashes"]["agent_claw/adapter-env"] = "b"*64
    assert _comparability([a], [b])[0]
