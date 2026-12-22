import sys

import pytest

from locomo_test import cli


@pytest.mark.parametrize("args", [
    ["run", "test.toml"],
    ["judge", "--input", "qa.csv"],
    ["check", "test.toml"],
    ["report", "results"],
])
def test_legacy_commands_require_explicit_opt_in(monkeypatch, capsys, args):
    calls = []
    monkeypatch.setattr(cli, "cmd_" + args[0], calls.append)
    monkeypatch.setattr(sys, "argv", ["locomo-test", *args])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert not calls
    error = capsys.readouterr().err
    assert "memory-bench" in error and "--enable-legacy" in error

    monkeypatch.setattr(sys, "argv", ["locomo-test", "--enable-legacy", *args])
    cli.main()
    assert len(calls) == 1
    warning = capsys.readouterr().err
    assert "locomo-test" in warning and "memory-bench" in warning


def test_legacy_help_is_available_without_opt_in(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["locomo-test", "--help"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert "memory-bench" in capsys.readouterr().out


def test_enabled_judge_loads_config_and_copies_input(tmp_path, monkeypatch):
    from locomo_test import judge

    config = tmp_path / "test.toml"
    config.write_text('[general]\nmemory_mode = "none"\n')
    (tmp_path / "env.toml").write_text(
        '[gateway]\ntoken = "test"\nstate_dir = "state"\n'
        '[judge]\napi_key = "test"\nmodel = "configured-judge"\n'
    )
    source = tmp_path / "answers.csv"
    source.write_text("question,expected,response\nQ,A,A\n")
    calls = []
    monkeypatch.setattr(judge, "run_judge", lambda cfg, out: calls.append((cfg.judge_env.model, out)))
    monkeypatch.setattr(sys, "argv", [
        "locomo-test", "--enable-legacy", "judge", "--config", str(config), "--input", str(source),
    ])
    cli.main()
    assert calls == [("configured-judge", str(tmp_path))]
    assert (tmp_path / "qa_results.csv").read_bytes() == source.read_bytes()
