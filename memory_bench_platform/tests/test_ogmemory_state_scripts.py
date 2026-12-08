import importlib
import json
import pytest
from memory_bench_platform.paths import SKILLS_ROOT


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(SKILLS_ROOT / "memories/ogmemory/scripts"))
    return importlib.import_module("probe_logical_state"), importlib.import_module("reset_logical_state")


def empty():
    return dict(vector_rows=0, scopes=0, usage_rows=0, agfs_files=0, chroma_files=0, pending=0)


@pytest.mark.parametrize("key", list(empty()))
def test_reset_rejects_residue_and_background_writes(scripts, key):
    probe, reset = scripts
    dirty = empty() | {key: 1}
    with pytest.raises(ValueError):
        reset.verify_empty(lambda: dirty)
    samples = iter([empty(), dirty])
    with pytest.raises(ValueError):
        reset.verify_empty(lambda: next(samples))


def test_probe_independent_and_sensitive_to_real_counts(scripts):
    probe, reset = scripts
    assert reset.verify_empty(empty) == probe.digest(empty())
    assert probe.digest(empty() | {"vector_rows": 1}) != probe.digest(empty())
    with pytest.raises(ValueError):
        probe.digest({"ok":True, "state_digest":"a"*64})
    with pytest.raises(ValueError):
        probe.digest(empty() | {"pending": 1})


def test_unknown_ownership_and_failure_do_not_publish_details(scripts, monkeypatch, capsys):
    probe, reset = scripts
    monkeypatch.delenv("OGMEM_STATE_MODE", raising=False)
    with pytest.raises(ValueError):
        probe.observe()
    def broken():
        raise RuntimeError("secret-sentinel")
    assert probe.emit(broken) == 1
    message = capsys.readouterr().out
    assert "secret-sentinel" not in message
    assert json.loads(message)["ok"] is False

def test_only_verified_done_receipts_are_settled(scripts, tmp_path):
    probe, _ = scripts
    done = tmp_path / ".outbox-done"
    done.mkdir()
    receipt = done / "x.json"
    receipt.write_text('{"status":"DONE"}')
    assert not probe.unsettled(receipt)
    receipt.write_text('{"status":"FAILED"}')
    assert probe.unsettled(receipt)
    assert probe.unsettled(tmp_path / ".outbox/dlq/x.json")
    assert probe.unsettled(tmp_path / ".outbox/x.processing")


def test_fresh_rounds_replace_only_owned_project(tmp_path, monkeypatch):
    import yaml
    from test_profiling_experiment import _files, _fake_run, RecordingDocker
    from memory_bench_platform import profiling_experiment as experiment
    path, _ = _files(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw["experiment"] = dict(fresh=True, cleanup_owned_deployment=True, state_policy="reset_each_run")
    raw["memories"]["mem0"].update(skill="ogmemory", service_endpoints={"VECTOR_URL":"vector"}, environment={"OGMEM_STATE_MODE":"fresh-instance-v1"})
    raw.pop("shared_memory_instances")
    combo = raw["combinations"][0]
    combo.pop("memory_instance")
    combo.update(memory="mem0", memory_integration="backend_direct", vector="db")
    raw["vectors"] = {"db": dict(image={"name":"example/db:1"}, container_port=5432,
                                 healthcheck=["CMD", "true"])}
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    docker.projects["other-experiment"] = {"sentinel": "preserve"}
    monkeypatch.setattr(experiment, "run_deployment", _fake_run(tmp_path))
    result = experiment.run_experiment(path, None, tmp_path, docker, repeat=2)
    assert result.status == "completed"
    assert len(docker.removed_projects) == 2
    assert docker.projects == {"other-experiment": {"sentinel": "preserve"}}
    raw["vectors"]["db"]["state_mounts"] = [{"target": "/shared"}]
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError, match="disposable"):
        experiment.run_experiment(path, None, tmp_path, docker)


@pytest.mark.parametrize("override", [dict(hostaddr="127.0.0.1"), dict(port="5433"), dict(user="other"),
                                      dict(options="-c search_path=other"), dict(service="external")])
def test_dsn_override_is_never_owned(scripts, override):
    probe, _ = scripts
    dsn = dict(host="vector", port="5432", user="gaussdb", dbname="postgres", password="private")
    assert probe.owned_dsn(dsn)
    assert not probe.owned_dsn(dsn | override)
