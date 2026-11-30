import os
from pathlib import Path

import pytest
import yaml

from memory_bench_platform.experiment_config import configured_command
from memory_bench_platform import cli


def config(tmp_path, **updates):
    (tmp_path / "data.json").write_text("[]")
    raw = {"schema": "experiment/1", "run": {
        "benchmark": "locomo", "agent": "openclaw", "memory_backend": "ogmemory",
        "data_path": "data.json", "qa_concurrency": 4}}
    raw.update(updates)
    p = tmp_path / "experiment.yaml"
    p.write_text(yaml.safe_dump(raw))
    return p


def test_relative_paths_and_old_parser(tmp_path, monkeypatch):
    p = config(tmp_path)
    monkeypatch.chdir(tmp_path.parent)
    with configured_command(p, "run") as argv:
        args = cli.build_parser().parse_args(argv)
    assert args.data_path == str(tmp_path / "data.json")
    assert args.qa_concurrency == 4
    assert args.memory_integration == "backend_direct"


def test_cli_dispatch_uses_existing_runner(tmp_path, monkeypatch):
    p = config(tmp_path)
    calls = []
    monkeypatch.setattr(cli, "_main", lambda args, parser: calls.append(args))
    cli.main(["run", "--config", str(p)])
    assert len(calls) == 1
    assert calls[0].benchmark == "locomo"
    assert calls[0].config is None
    with pytest.raises(SystemExit):
        cli.main(["run", "--config", str(p), "--agent", "other"])
    assert len(calls) == 1


def test_env_precedence_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("EXPERIMENT_TEST_SHELL", "shell")
    (tmp_path / ".env").write_text("EXPERIMENT_TEST_FILE=file\nEXPERIMENT_TEST_SHELL=dotenv\n")
    p = config(tmp_path, env_file=".env", environment={
        "EXPERIMENT_TEST_GENERATED": "${EXPERIMENT_TEST_FILE}",
        "EXPERIMENT_TEST_SHELL": "yaml"})
    with pytest.raises(RuntimeError):
        with configured_command(p, "run"):
            assert os.environ["EXPERIMENT_TEST_GENERATED"] == "file"
            assert os.environ["EXPERIMENT_TEST_SHELL"] == "shell"
            raise RuntimeError("simulate failed run")
    assert "EXPERIMENT_TEST_GENERATED" not in os.environ
    assert "EXPERIMENT_TEST_FILE" not in os.environ
    assert os.environ["EXPERIMENT_TEST_SHELL"] == "shell"


def test_managed_dispatch_and_legacy(tmp_path, monkeypatch):
    d = tmp_path / "deployment.yaml"
    d.write_text("schema: deployment/1\n")
    p = config(tmp_path, run=None, deployment={"config": "deployment.yaml"})
    calls = []
    monkeypatch.setattr(cli, "_main", lambda args, parser: calls.append(args))
    cli.main(["experiment", "--config", str(p)])
    assert calls[0].config == d
    cli.main(["experiment", "--config", str(d)])
    assert calls[1].config == d
    with pytest.raises(ValueError, match="never deploys"):
        with configured_command(p, "run"):
            pass


@pytest.mark.parametrize("updates", [
    {"unexpected": "secret-do-not-print"},
    {"run": {"benchmark": "locomo"}},
    {"run": None},
    {"deployment": {"config": "deployment.yaml"}},
])
def test_invalid_configs(tmp_path, updates):
    p = config(tmp_path, **updates)
    with pytest.raises(ValueError) as exc:
        with configured_command(p, "run"):
            pass
    assert "secret-do-not-print" not in str(exc.value)


def test_no_recursive_deployment_reference(tmp_path):
    p = config(tmp_path, run=None, deployment={"config": "experiment.yaml"})
    with pytest.raises(ValueError, match="deployment/1"):
        with configured_command(p, "experiment"):
            pass


def test_plugin_options_and_environment_reach_existing_runner(tmp_path, monkeypatch):
    p = config(tmp_path)
    raw = yaml.safe_load(p.read_text())
    raw["run"].update(memory_integration="agent_plugin", qa_concurrency=1,
                      judge_concurrency=4)
    raw["environment"] = {"EXPERIMENT_TEST_PLUGIN": "configured"}
    p.write_text(yaml.safe_dump(raw))
    calls = []
    def execute(args, parser):
        calls.append((args, os.environ.get("EXPERIMENT_TEST_PLUGIN")))
    monkeypatch.setattr(cli, "_main", execute)
    cli.main(["run", "--config", str(p)])
    assert calls[0][0].memory_integration == "agent_plugin"
    assert calls[0][0].judge_concurrency == 4
    assert calls[0][1] == "configured"
    assert "EXPERIMENT_TEST_PLUGIN" not in os.environ


def test_missing_data_stops_before_runner(tmp_path, monkeypatch):
    p = config(tmp_path)
    (tmp_path / "data.json").unlink()
    monkeypatch.setattr(cli, "_main", lambda *args: pytest.fail("runner must not execute"))
    with pytest.raises(SystemExit):
        cli.main(["run", "--config", str(p)])


def test_yaml_error_does_not_echo_secret(tmp_path, capsys):
    p = tmp_path / "bad.yaml"
    p.write_text('schema: experiment/1\nenvironment: [secret-do-not-print')
    with pytest.raises(SystemExit):
        cli.main(["run", "--config", str(p)])
    assert "secret-do-not-print" not in capsys.readouterr().err


@pytest.mark.parametrize("expression", ["${TEST_MEMORY_BACKEND}", "${TEST_MEMORY_BACKEND:-ogmemory}"])
def test_run_options_see_environment_defaults(tmp_path, monkeypatch, expression):
    key = "TEST_MEMORY_BACKEND"
    monkeypatch.delenv(key, raising=False)
    p = config(tmp_path, environment={key: "mem0"})
    raw = yaml.safe_load(p.read_text())
    raw["run"]["memory_backend"] = expression
    p.write_text(yaml.safe_dump(raw))
    with configured_command(p, "run") as argv:
        assert cli.build_parser().parse_args(argv).memory_backend == "mem0"
    assert key not in os.environ


def test_managed_dotenv_precedence_and_cleanup(tmp_path, monkeypatch):
    shell, outer, inner, default, reference = (
        "ORDER_SHELL", "ORDER_OUTER", "ORDER_INNER", "ORDER_DEFAULT", "ORDER_REFERENCE"
    )
    keys = [shell, outer, inner, default, reference]
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(shell, "shell")
    (tmp_path / "outer.env").write_text(f"{shell}=outer\n{outer}=outer\n")
    (tmp_path / "inner.env").write_text(f"{shell}=inner\n{outer}=inner\n{inner}=inner\n")
    deployment = tmp_path / "deployment.yaml"
    deployment.write_text("schema: deployment/1\nenv_file: inner.env\n")
    p = config(tmp_path, run=None, env_file="outer.env", deployment={"config": "${ORDER_REFERENCE}"},
               environment={shell: "yaml", outer: "yaml", inner: "yaml",
                            default: "${ORDER_INNER}", reference: "deployment.yaml"})

    def execute(args, parser):
        assert args.config == deployment
        assert [os.environ[key] for key in keys] == ["shell", "outer", "inner", "inner", "deployment.yaml"]
        raise RuntimeError("simulated runner failure")

    monkeypatch.setattr(cli, "_main", execute)
    with pytest.raises(RuntimeError, match="simulated runner failure"):
        cli.main(["experiment", "--config", str(p)])
    assert os.environ[shell] == "shell"
    assert all(key not in os.environ for key in keys[1:])
