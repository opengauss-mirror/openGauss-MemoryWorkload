import json
from pathlib import Path

import pytest
import yaml

from test_deployment_config import fixture_config
from test_deployment_lifecycle import RecordingDocker


def _files(tmp_path):
    config, raw = fixture_config(tmp_path)
    raw["combinations"] = raw["combinations"][:1]
    config.write_text(yaml.safe_dump(raw), encoding="utf-8")
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({"schema": "profiling/1", "targets": ["memory"],
                                       "hardware": {"stat": "off"}}), encoding="utf-8")
    return config, profile


def _fake_run(tmp_path, *, return_code=0):
    def run(*args, **kwargs):
        from datetime import datetime, timezone
        plans = kwargs['attempts']
        suite = tmp_path / "runs" / f"suite-sample-{plans[0]['round']}"
        suite.mkdir(exist_ok=True)
        records = []
        for plan in plans:
            now = datetime.now(timezone.utc).isoformat()
            plan.update(status='completed' if return_code == 0 else 'failed',
                        failure_kind=None if return_code == 0 else 'unknown_failure',
                        started_at=now, ended_at=now)
            records.append(dict(run_id=plan['run_id'], combination=plan['combination'],
                                status='passed' if return_code == 0 else 'failed'))
            child = tmp_path / "runs" / plan['run_id']
            (child / "reports").mkdir(parents=True, exist_ok=True)
            for name in ("run.json", "reports/summary.json", "reports/case_results.json"):
                (child / name).write_text("{}")
        (suite / "suite_summary.json").write_text(json.dumps({"combinations": records, "attempts": plans}))
        kwargs['on_attempt']()
        return return_code
    return run


def test_experiment_deploy_verify_run_analyze_order(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module, deployment_run, result_analysis
    from test_deployment_run import _successful_native
    config, profile = _files(tmp_path)
    docker = RecordingDocker()
    calls = []
    real_deploy, real_status = module.deploy, module.status
    monkeypatch.setattr(module, "deploy", lambda *args: calls.append("deploy") or real_deploy(*args))
    monkeypatch.setattr(module, "status", lambda *args: calls.append("verify") or real_status(*args))
    def fake_run(*args, **kwargs):
        calls.append("run")
        return deployment_run.run_deployment(*args, invoke=_successful_native, **kwargs)
    monkeypatch.setattr(module, "run_deployment", fake_run)
    monkeypatch.setattr(result_analysis, "analyze_run", lambda *_args: calls.append("analyze"))
    result = module.run_experiment(config, profile, tmp_path, docker)
    assert calls == ["deploy", "verify", "run", "analyze"]
    assert result.status == "completed"
    assert (result.archive_dir / "experiment.json").is_file()


def test_existing_deployment_is_never_cleaned(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    docker = RecordingDocker()
    module.deploy(config, tmp_path, docker)
    monkeypatch.setattr(module, "run_deployment", _fake_run(tmp_path))
    removed = []
    monkeypatch.setattr(module, "undeploy", lambda *args: removed.append(args))
    result = module.run_experiment(config, profile, tmp_path, docker,
                                   cleanup_owned_deployment=True)
    assert result.owned_deployment is False
    assert removed == []


def test_existing_deployment_rejects_different_supplied_yaml(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    docker = RecordingDocker()
    module.deploy(config, tmp_path, docker)
    changed = tmp_path / "different.yaml"
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["combinations"][0]["data_path"] = "./other-data.json"
    (tmp_path / "other-data.json").write_text("[]", encoding="utf-8")
    changed.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(module, "run_deployment", lambda *_args, **_kwargs:
                        pytest.fail("mismatched deployment must not run"))
    with pytest.raises(RuntimeError, match="deployment.*config.*mismatch"):
        module.run_experiment(changed, profile, tmp_path, docker)
    assert module.DeploymentStore(tmp_path).read("suite").config_path == str(config.resolve())


def test_owned_cleanup_only_when_requested(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    docker = RecordingDocker()
    monkeypatch.setattr(module, "run_deployment", _fake_run(tmp_path))
    result = module.run_experiment(config, profile, tmp_path, docker,
                                   cleanup_owned_deployment=True)
    assert result.owned_deployment is True
    assert not (tmp_path / ".memory-bench" / "deployments" / "suite").exists()
    assert (result.archive_dir / "experiment.json").is_file()


def test_interrupted_experiment_removes_readonly_history(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    from test_deployment_more_plugins import fixture

    config, raw = fixture(tmp_path, "memos")
    raw["experiment"] = {"fresh": True, "cleanup_owned_deployment": True}
    config.write_text(yaml.safe_dump(raw))
    history = None

    def interrupt(*args, **kwargs):
        nonlocal history
        state = module.DeploymentStore(tmp_path).read("suite")
        runtime = Path(state.plugin_runtimes["claw-common"]["directory"])
        history = runtime / "qa-workspace/history"
        history.mkdir(parents=True)
        (history / "trace-1.txt").write_text("synthetic history")
        history.chmod(0o555)
        raise KeyboardInterrupt

    monkeypatch.setattr(module, "run_deployment", interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            module.run_experiment(config, None, tmp_path, RecordingDocker())
    finally:
        if history is not None and history.exists():
            history.chmod(0o755)
    assert history is not None
    assert not module.DeploymentStore(tmp_path).directory("suite").exists()


def test_run_failure_retains_experiment_archive(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    monkeypatch.setattr(module, "run_deployment", _fake_run(tmp_path, return_code=1))
    result = module.run_experiment(config, profile, tmp_path, RecordingDocker())
    assert result.status == "failed"
    assert json.loads((result.archive_dir / "experiment.json").read_text())["status"] == "failed"


def test_missing_suite_summary_is_not_reported_as_completed(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    monkeypatch.setattr(module, "run_deployment", lambda *args, **kwargs: 0)
    with pytest.raises(RuntimeError, match="suite summary"):
        module.run_experiment(config, profile, tmp_path, RecordingDocker())
    archived = list((tmp_path / "runs" / "experiments").glob("*/experiment.json"))
    assert len(archived) == 1
    assert json.loads(archived[0].read_text())["status"] == "failed"


@pytest.mark.parametrize('other_summary', [
    json.dumps({'combinations': [{'run_id': 'unrelated-run'}]}), '{',
])
def test_experiment_selects_planned_suite_when_another_summary_appears(tmp_path, monkeypatch, other_summary):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    native = _fake_run(tmp_path)

    def run(*args, **kwargs):
        other = tmp_path / 'runs' / f"suite-other-{kwargs['attempts'][0]['round']}"
        other.mkdir()
        (other / 'suite_summary.json').write_text(other_summary)
        return native(*args, **kwargs)

    monkeypatch.setattr(module, 'run_deployment', run)
    result = module.run_experiment(config, profile, tmp_path, RecordingDocker(), repeat=2)
    assert result.status == 'completed'
    assert [p.name for p in result.suite_dirs] == ['suite-sample-1', 'suite-sample-2']


def test_pressure_test_still_rejected(tmp_path):
    from memory_bench_platform.profiling_experiment import run_experiment
    config, profile = _files(tmp_path)
    with pytest.raises(ValueError, match="pressure-test"):
        run_experiment(config, profile, tmp_path, RecordingDocker(), pressure_test="many")
    assert not (tmp_path / ".memory-bench" / "deployments" / "suite").exists()


def test_plain_experiment_honors_cleanup_config_without_profiling(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, _ = _files(tmp_path)
    raw = yaml.safe_load(config.read_text())
    raw['experiment'] = {'fresh': True, 'cleanup_owned_deployment': True}
    config.write_text(yaml.safe_dump(raw))
    def run(*args, **kwargs):
        assert kwargs['profiling_config'] is None
        return _fake_run(tmp_path)(*args, **kwargs)
    monkeypatch.setattr(module, 'run_deployment', run)
    result = module.run_experiment(config, None, tmp_path, RecordingDocker())
    assert result.status == 'completed'
    assert not module.DeploymentStore(tmp_path).directory('suite').exists()


def test_fresh_experiment_never_deletes_existing_deployment(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, _ = _files(tmp_path)
    raw = yaml.safe_load(config.read_text())
    raw['experiment'] = {'fresh': True, 'cleanup_owned_deployment': True}
    config.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    module.deploy(config, tmp_path, docker)
    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw: pytest.fail('must not run'))
    with pytest.raises(RuntimeError, match='fresh experiment'):
        module.run_experiment(config, None, tmp_path, docker)
    assert module.DeploymentStore(tmp_path).directory('suite').exists()


def test_unsupported_platform_best_effort_keeps_skipped_hardware(tmp_path):
    from memory_bench_platform.profiling_config import load_profiling_config
    from memory_bench_platform.profiling_run import prepare_phase_sink
    _, profile = _files(tmp_path)
    selected = load_profiling_config(profile)
    selected = selected.model_copy(update={"external_targets": {
        "memory": type("Target", (), {"host_pid": 1,
                                         "cgroup_path": "/sys/fs/cgroup/example",
                                         "cpu_scope": None})()}})
    sink = prepare_phase_sink(selected, tmp_path / "profile-output", "r", {})
    sink.run_phase("ingest", ["memory"], lambda: None)
    status = json.loads((tmp_path / "profile-output" / "profiling" / "collector_status.json").read_text())
    assert status["items"][0]["state"] == "skipped"


def test_experiment_cli_routes_config_and_cleanup(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from memory_bench_platform import cli, deployment_docker, profiling_experiment
    config, profile = _files(tmp_path)
    seen = []
    monkeypatch.setattr(deployment_docker, "DockerClient", lambda: object())
    monkeypatch.setattr(profiling_experiment, "run_experiment", lambda *args, **kwargs:
                        seen.append((args, kwargs)) or SimpleNamespace(archive_dir=tmp_path, status="completed"))
    cli.main(["experiment", "--config", str(config), "--profiling-config", str(profile),
              "--cleanup-owned-deployment"])
    assert seen[0][1]["cleanup_owned_deployment"] is True
    assert capsys.readouterr().out.strip() == str(tmp_path)


def test_preparation_failure_with_planned_context_preserves_failed_experiment(tmp_path,monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config,profile=_files(tmp_path)
    def failed_run(*args,**kwargs):
        row=kwargs['attempts'][0]
        row.update(status='failed', failure_kind='system_failure')
        child=tmp_path/'runs'/row['run_id']; (child/'records').mkdir(parents=True)
        (child/'records'/'deployment_context.json').write_text('{}')
        suite=tmp_path/'runs'/'suite-test'; suite.mkdir()
        (suite/'suite_summary.json').write_text(json.dumps({'combinations':[{'run_id':row['run_id'],'combination':row['combination'],'status':'failed'}]}))
        return 1
    monkeypatch.setattr(module,'run_deployment',failed_run)
    result=module.run_experiment(config,profile,tmp_path,RecordingDocker())
    assert result.status=='failed'


def _repeated_native(tmp_path, monkeypatch, *, failure=None, missing_files=()):
    from memory_bench_platform import profiling_experiment as module
    from memory_bench_platform import deployment_run, result_analysis
    config, raw = fixture_config(tmp_path)
    _, profile = _files(tmp_path)
    raw['experiment'] = {'repeat': 2, 'state_policy': 'reset_each_run'}
    raw['shared_memory_instances']['mem0-common']['preparation'] = {
        name: {'enabled': True, 'target': 'memory', 'command': [name]}
        for name in ('reset_before_run', 'state_probe')}
    config.write_text(yaml.safe_dump(raw))
    events, analyzed = [], []

    class Docker(RecordingDocker):
        def exec_json(self, container, command, **kwargs):
            if command[0] in ('reset_before_run', 'state_probe'):
                events.append(command[0])
                if failure == 'reset' and events.count('reset_before_run') == 3:
                    return {'ok': False}
                return {'ok': True, 'state_digest': 'a' * 64}
            return super().exec_json(container, command, **kwargs)

    def invoke(argv, *, env, cwd):
        path = next((cwd / 'runs/experiments').glob('*/experiment.json'))
        planned = json.loads(path.read_text())
        assert len(planned['attempts']) == 4
        run_id = argv[argv.index('--run-id') + 1]
        row = next(a for a in planned['attempts'] if a['run_id'] == run_id)
        assert row['status'] == 'running' and row['started_at']
        child = cwd / 'runs' / run_id
        context = json.loads((child / 'records/deployment_context.json').read_text())
        assert context['preparation_result']['round'] == row['round']
        events.append(('run', row['round'], row['combination']))
        if failure == 'interrupt':
            raise KeyboardInterrupt
        return 0

    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw:
                        deployment_run.run_deployment(*a, invoke=invoke, **kw))
    monkeypatch.setattr(result_analysis, 'analyze_run', lambda p: analyzed.append(p))
    # No child archive is needed for a reset failure; successful calls write the
    # same minimal archive contract used by existing orchestration tests.
    original = invoke
    def native(argv, *, env, cwd):
        rc = original(argv, env=env, cwd=cwd)
        child = cwd / 'runs' / argv[argv.index('--run-id') + 1]
        (child / 'reports').mkdir(exist_ok=True)
        for name in ('run.json', 'reports/summary.json', 'reports/case_results.json'):
            if events[-1] == ('run', 1, 'claw-common') and name in missing_files:
                continue
            (child / name).write_text('{}')
        return rc
    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw:
                        deployment_run.run_deployment(*a, invoke=native, **kw))
    return module, config, profile, Docker(), events, analyzed


def test_repeat_plans_every_attempt_before_workload_and_prepares_each_round(tmp_path, monkeypatch):
    module, config, profile, docker, events, analyzed = _repeated_native(tmp_path, monkeypatch)
    result = module.run_experiment(config, profile, tmp_path, docker)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'completed' and data['schema'] == 'profiling-experiment/2'
    assert len(result.suite_dirs) == 2 and result.suite_dir == result.suite_dirs[0]
    assert len(set(a['run_id'] for a in data['attempts'])) == 4
    assert [(a['round'], a['combination'], a['status']) for a in data['attempts']] == [
        (r, c, 'completed') for r in (1, 2) for c in ('claw-common', 'worker-common')]
    assert events.count('reset_before_run') == 4 and events.count('state_probe') == 12
    assert len(analyzed) == 4
    for row in data['attempts']:
        assert row['started_at'] <= row['ended_at'] and row['failure_kind'] is None
        assert row['preparation'] == {'state_verified': True, 'state_digest': 'a' * 64}


def test_owned_repeat_collects_disjoint_proxy_windows(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module, deployment_run
    from memory_bench_platform import result_analysis, token_proxy_audit as audit, token_usage as tokens
    from memory_bench_platform.deployment_config import load_deployment, resolve_groups
    from memory_bench_platform.deployment_compose import TOKEN_PROXY_SERVICE
    from memory_bench_platform.token_proxy import Audit

    config, profile = _files(tmp_path)
    raw = yaml.safe_load(config.read_text())
    raw['experiment'] = {'repeat': 2, 'cleanup_owned_deployment': True}
    raw['memories']['mem0']['model_proxy'] = {
        'image': {'name': 'example/proxy:1'}, 'llm_base_url': 'http://model.invalid/v1',
        'llm_environment': 'LLM_BASE_URL'}
    raw['memories']['mem0']['environment_from'] = {'LLM_BASE_URL': 'TEST_LLM_BASE_URL'}
    monkeypatch.setenv('TEST_LLM_BASE_URL', 'http://model.invalid/v1')
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(result_analysis, 'analyze_run', lambda _: None)
    collected, roots = [], []
    real_deploy = module.deploy

    def deploy(*args):
        state = real_deploy(*args)
        group, = resolve_groups(load_deployment(config))
        root = module.DeploymentStore(tmp_path).directory('suite') / group.project_key / 'state' / TOKEN_PROXY_SERVICE / '0/audit'
        Audit(root, 'mem0')
        return state

    monkeypatch.setattr(module, 'deploy', deploy)

    def invoke(argv, *, env, cwd):
        child = cwd / 'runs' / argv[argv.index('--run-id') + 1]
        source = Path(env['MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR'])
        if source.is_symlink():
            pytest.fail('audit window must have its own ownership directory')
        # The live files are reached through the window links on repeated runs.
        events = source / 'requests.jsonl'
        ctx = {'run_id': child.name, 'run_dir': str(child), 'memory_backend': 'mem0',
               'memory_token_source': 'model_proxy', 'memory_integration': 'agent_plugin'}
        with monkeypatch.context() as scoped:
            for key in ('MEMORY_BENCH_MEMORY_TOKEN_SOURCE', 'MEMORY_BENCH_TOKEN_PROXY_EXCLUSIVE',
                        'MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR'):
                scoped.setenv(key, env[key])
            tokens.initialize(ctx)
            start = audit.begin(ctx)
            assert start is not None, 'each repeat must acquire its own proxy window'
            row = {'schema_version': 'token-request/1', 'proxy_id': start['proxy_id'],
                   'request_id': child.name, 'model_kind': 'llm', 'endpoint': 'chat/completions', 'model': 'test'}
            with events.open('a') as stream:
                stream.write(json.dumps(dict(row, event='started')) + '\n')
                stream.write(json.dumps(dict(row, event='finished', usage={'prompt_tokens': 2, 'completion_tokens': 1},
                                             outcome='succeeded', http_status=200)) + '\n')
            audit.finish(ctx, start)
            collected.append(tokens.rebuild(child)['observed_memory_llm_tokens'])
            roots.append(source)
            assert audit.begin({**ctx, 'run_id': 'foreign'}) is None
        (child / 'reports').mkdir(exist_ok=True)
        for name in ('run.json', 'reports/summary.json', 'reports/case_results.json'):
            (child / name).write_text('{}')
        return 0

    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw:
                        deployment_run.run_deployment(*a, invoke=invoke, **kw))
    result = module.run_experiment(config, profile, tmp_path, RecordingDocker())
    assert result.status == 'completed' and collected == [3, 3]
    assert roots[0] != roots[1]
    assert all((tmp_path / 'runs' / p.name / 'records/token-usage/model-proxy-window.jsonl').exists()
               for p in roots)


def test_repeat_reset_failure_counts_without_a_native_run_and_continues(tmp_path, monkeypatch):
    module, config, profile, docker, events, _ = _repeated_native(tmp_path, monkeypatch, failure='reset')
    result = module.run_experiment(config, profile, tmp_path, docker)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'failed' and len(result.suite_dirs) == 2
    failed = data['attempts'][2]
    assert failed['status'] == 'failed' and failed['failure_kind'] == 'system_failure'
    assert failed['started_at'] and failed['ended_at']
    assert not (tmp_path / 'runs' / failed['run_id'] / 'run.json').exists()
    assert data['attempts'][3]['status'] == 'completed'
    assert len([e for e in events if isinstance(e, tuple)]) == 3


@pytest.mark.parametrize('archive_file', [
    'run.json', 'reports/summary.json', 'reports/case_results.json',
])
def test_successful_archive_analysis_is_not_repeated_and_repeat_still_compares(tmp_path, monkeypatch, archive_file):
    from memory_bench_platform import profiling_experiment as module, deployment_run, result_analysis
    from test_deployment_run import _successful_native
    config, raw = fixture_config(tmp_path)
    raw['hardware_profile'] = 'arm237'
    raw['experiment'] = {'repeat': 2}
    config.write_text(yaml.safe_dump(raw))
    reads = []
    load_json = result_analysis._load_json

    def read_once(path):
        if path.relative_to(tmp_path / 'runs').as_posix().endswith('/' + archive_file):
            if path in reads:
                raise OSError('archive unavailable on second analysis')
            reads.append(path)
        return load_json(path)

    monkeypatch.setattr(result_analysis, '_load_json', read_once)
    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw:
                        deployment_run.run_deployment(*a, invoke=_successful_native, **kw))
    compared = []

    def compare(baselines, candidates, **kwargs):
        data = json.loads((candidates[0] / 'experiment.json').read_text())
        assert data['status'] == 'completed' and len(data['suite_dirs']) == 2
        assert all(a['status'] == 'completed' and a['failure_kind'] is None
                   and a['ended_at'] for a in data['attempts'])
        compared.append(True)
        output = tmp_path / 'compared'
        output.mkdir()
        (output / 'compare.json').write_text(json.dumps({'total_verdict': 'inconclusive'}))
        return output

    monkeypatch.setattr(module, 'run_compare', compare)
    result = module.run_experiment(config, None, tmp_path, RecordingDocker(), compare_baseline=True)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'completed' and compared == [True]
    assert len(reads) == len(data['attempts']) == 4
    assert {p for p in reads} == {tmp_path / 'runs' / a['run_id'] / archive_file
                                 for a in data['attempts']}
    assert all((tmp_path / 'runs' / a['run_id'] / 'reports/analysis.json').is_file()
               for a in data['attempts'])
    assert len([s for s in data['steps'] if s['step'] == 'analyze' and s['state'] == 'completed']) == 4
    assert data['comparison']['status'] == 'completed'


def test_failed_archive_analysis_is_not_retried_and_repeat_still_compares(tmp_path, monkeypatch):
    from memory_bench_platform import result_analysis
    module, config, profile, docker, events, _ = _repeated_native(tmp_path, monkeypatch)
    raw = yaml.safe_load(config.read_text())
    raw['hardware_profile'] = 'arm237'
    config.write_text(yaml.safe_dump(raw))
    analyzed = []

    def analyze(path):
        analyzed.append(path)
        if path == analyzed[0]:
            raise RuntimeError('archive unavailable')

    monkeypatch.setattr(result_analysis, 'analyze_run', analyze)
    compared = []

    def compare(baselines, candidates, **kwargs):
        data = json.loads((candidates[0] / 'experiment.json').read_text())
        assert data['status'] == 'failed' and len(data['suite_dirs']) == 2
        assert all(a['ended_at'] for a in data['attempts'])
        compared.append(True)
        output = tmp_path / 'compared'
        output.mkdir()
        (output / 'compare.json').write_text(json.dumps({'total_verdict': 'inconclusive'}))
        return output

    monkeypatch.setattr(module, 'run_compare', compare)
    result = module.run_experiment(config, profile, tmp_path, docker, compare_baseline=True)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'failed' and compared == [True]
    assert analyzed.count(analyzed[0]) == 1
    assert data['attempts'][0]['failure_kind'] == 'harness_failure'
    assert data['attempts'][0]['reason'] == 'archive_analysis_failed'
    assert all(a['status'] == 'completed' for a in data['attempts'][1:])
    assert len([e for e in events if isinstance(e, tuple)]) == 4
    assert data['comparison']['status'] == 'completed'
    assert any(s['step'] == 'analyze' and s['state'] == 'unavailable'
               and s['run_id'] == analyzed[0].name for s in data['steps'])


@pytest.mark.parametrize('missing_files', [
    ('run.json',), ('reports/summary.json',), ('reports/case_results.json',),
    ('run.json', 'reports/summary.json', 'reports/case_results.json'),
])
def test_success_without_complete_archive_fails_attempt_and_repeat_still_compares(tmp_path, monkeypatch, missing_files):
    module, config, profile, docker, events, analyzed = _repeated_native(
        tmp_path, monkeypatch, missing_files=missing_files)
    raw = yaml.safe_load(config.read_text())
    raw['hardware_profile'] = 'arm237'
    config.write_text(yaml.safe_dump(raw))
    compared = []

    def compare(baselines, candidates, **kwargs):
        data = json.loads((candidates[0] / 'experiment.json').read_text())
        assert data['status'] == 'failed' and len(data['suite_dirs']) == 2
        assert all(a['ended_at'] for a in data['attempts'])
        compared.append(True)
        output = tmp_path / 'compared'
        output.mkdir()
        (output / 'compare.json').write_text(json.dumps({'total_verdict': 'inconclusive'}))
        return output

    monkeypatch.setattr(module, 'run_compare', compare)
    result = module.run_experiment(config, profile, tmp_path, docker, compare_baseline=True)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    first = data['attempts'][0]
    assert result.status == 'failed' and compared == [True]
    assert first['status'] == 'failed' and first['failure_kind'] == 'harness_failure'
    assert first['reason'] == 'archive_analysis_failed'
    assert first['preparation']['state_verified'] is False
    assert all(a['status'] == 'completed' for a in data['attempts'][1:])
    assert len([e for e in events if isinstance(e, tuple)]) == 4
    suite = json.loads((result.suite_dirs[0] / 'suite_summary.json').read_text())
    combination = suite['combinations'][0]
    assert combination['return_code'] == 0 and combination['status'] == 'failed'
    assert combination['analysis_error_type'] == 'FileNotFoundError'
    assert suite['attempts'][0] == first
    assert len(analyzed) == 3 and all(p.name != first['run_id'] for p in analyzed)
    assert any(s['step'] == 'analyze' and s['state'] == 'unavailable'
               and s['run_id'] == first['run_id'] for s in data['steps'])
    assert data['comparison']['status'] == 'completed'


def test_repeat_interruption_preserves_not_started_plan_and_stops(tmp_path, monkeypatch):
    module, config, profile, docker, events, _ = _repeated_native(tmp_path, monkeypatch, failure='interrupt')
    result = module.run_experiment(config, profile, tmp_path, docker)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'failed' and len(result.suite_dirs) == 1
    assert data['attempts'][0]['status'] == 'cancelled'
    assert all(a['status'] == 'planned' and a['started_at'] is None for a in data['attempts'][1:])
    assert len([e for e in events if isinstance(e, tuple)]) == 1


@pytest.mark.parametrize('value', [0, -1, True, 1.5])
def test_repeat_api_invalid_override_rejected_before_deploy(tmp_path, value):
    from memory_bench_platform.profiling_experiment import run_experiment
    config, profile = _files(tmp_path)
    with pytest.raises(ValueError, match='repeat'):
        run_experiment(config, profile, tmp_path, RecordingDocker(), repeat=value)
    assert not (tmp_path / '.memory-bench/deployments').exists()


def test_confirmation_requires_compare_mode_before_deploy(tmp_path):
    from memory_bench_platform.profiling_experiment import run_experiment
    config, profile = _files(tmp_path)
    with pytest.raises(ValueError, match='confirm'):
        run_experiment(config, profile, tmp_path, RecordingDocker(), confirm_of=tmp_path / 'discovery')
    assert not (tmp_path / '.memory-bench/deployments').exists()


def test_experiment_repeat_cli_optional_overrides(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from memory_bench_platform import cli, deployment_docker, profiling_experiment
    config, _ = _files(tmp_path)
    seen = []
    monkeypatch.setattr(deployment_docker, 'DockerClient', lambda: object())
    monkeypatch.setattr(profiling_experiment, 'run_experiment', lambda *a, **kw:
                        seen.append(kw) or SimpleNamespace(archive_dir=tmp_path, status='completed'))
    cli.main(['experiment', '--config', str(config)])
    assert seen[-1]['repeat'] is None and seen[-1]['compare_baseline'] is None
    cli.main(['experiment', '--config', str(config), '--repeat', '2', '--compare-baseline', '--confirm-of', str(tmp_path)])
    assert seen[-1]['repeat'] == 2 and seen[-1]['compare_baseline'] is True
    assert seen[-1]['confirm_of'] == tmp_path


@pytest.mark.parametrize('compare_error', [False, True])
def test_automatic_compare_result_never_changes_workload_status(tmp_path, monkeypatch, compare_error):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    monkeypatch.setattr(module, 'run_deployment', _fake_run(tmp_path))
    def compare(baseline, candidates, **kwargs):
        data = json.loads((candidates[0] / 'experiment.json').read_text())
        assert data['status'] == 'completed' and len(data['attempts']) == 1
        assert baseline == [] and kwargs['against_baseline'] is True
        assert kwargs['baseline_dir'].is_relative_to(candidates[0])
        if compare_error:
            raise RuntimeError('secret from comparison backend')
        output = tmp_path / 'compared'; output.mkdir()
        (output / 'compare.json').write_text(json.dumps({'total_verdict': 'inconclusive'}))
        return output
    monkeypatch.setattr(module, 'run_compare', compare)
    # Automatic registry lookup requires an explicit hardware scope even when empty.
    raw = yaml.safe_load(config.read_text()); raw['hardware_profile'] = 'arm237'
    config.write_text(yaml.safe_dump(raw))
    result = module.run_experiment(config, profile, tmp_path, RecordingDocker(), compare_baseline=True)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'completed'
    assert data['comparison']['status'] == ('failed' if compare_error else 'completed')
    assert 'secret' not in json.dumps(data)




def _registry_for_experiment(tmp_path, config):
    from memory_bench_platform.flywheel.snapshot import build_snapshot
    from memory_bench_platform.deployment_context import hash_dataset
    from flywheel_fixtures import native_run
    from test_flywheel_baseline import force
    template = build_snapshot(native_run(tmp_path / 'template'))
    work = template['fingerprint']['workload']
    work.update(dataset_sha256=hash_dataset(tmp_path / 'data.json'), topology={
        'agent': 'claw', 'memory': 'mem0', 'agent_replicas': 1,
        'gateway_pool': None, 'vector': None, 'graph': None, 'mock': None})
    raw = yaml.safe_load(config.read_text())
    work['memory_integration'] = raw['combinations'][0]['memory_integration']
    raw['hardware_profile'] = work['hardware_profile']
    config.write_text(yaml.safe_dump(raw))
    return force(tmp_path, template, tmp_path / 'baselines')


def test_registry_policy_and_bytes_frozen_before_candidate(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    registry = _registry_for_experiment(tmp_path, config)
    original = registry.read_bytes()
    policy = json.loads(original)['comparison_policy']
    def run(*args, **kwargs):
        assert kwargs['comparison_policies'] == {'claw-common': policy}
        data = json.loads(next((tmp_path / 'runs/experiments').glob('*/experiment.json')).read_text())
        assert data['comparison_policies'] == {'claw-common': policy}
        registry.write_text('{}')  # Concurrent reset cannot change this experiment's baseline.
        return _fake_run(tmp_path)(*args, **kwargs)
    def compare(*args, **kwargs):
        assert (kwargs['baseline_dir'] / registry.name).read_bytes() == original
        raise ValueError('comparison_test_stop')
    monkeypatch.setattr(module, 'run_deployment', run)
    monkeypatch.setattr(module, 'run_compare', compare)
    assert module.run_experiment(config, profile, tmp_path, RecordingDocker(), compare_baseline=True).status == 'completed'


def test_registry_policy_conflict_rejects_before_candidate(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    from test_flywheel_compare import options
    config, profile = _files(tmp_path)
    _registry_for_experiment(tmp_path, config)
    raw = yaml.safe_load(config.read_text())
    raw['experiment'] = {'comparison_policy': options(quality_margin=.05).policy()}
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw: pytest.fail('policy must freeze before workload'))
    with pytest.raises(ValueError, match='policy'):
        module.run_experiment(config, profile, tmp_path, RecordingDocker(), compare_baseline=True)


def test_post_probe_failure_is_not_reclassified_by_analysis_failure(tmp_path, monkeypatch):
    from memory_bench_platform import result_analysis
    module, config, profile, docker, _, _ = _repeated_native(tmp_path, monkeypatch)
    original = docker.exec_json
    probes = []
    def probe(container, command, **kwargs):
        if command == ['state_probe']:
            probes.append(True)
            if len(probes) == 3:
                return {'ok': False}
        return original(container, command, **kwargs)
    docker.exec_json = probe
    def broken(_):
        raise RuntimeError('archive unavailable')
    monkeypatch.setattr(result_analysis, 'analyze_run', broken)
    result = module.run_experiment(config, profile, tmp_path, docker)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'failed'
    assert data['attempts'][0]['failure_kind'] == 'system_failure'








def test_repeat_api_can_override_yaml_without_enabling_comparison(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, profile = _files(tmp_path)
    raw = yaml.safe_load(config.read_text())
    raw['experiment'] = {'repeat': 2, 'compare_baseline': True}
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(module, 'run_deployment', _fake_run(tmp_path))
    monkeypatch.setattr(module, 'run_compare', lambda *a, **kw: pytest.fail('explicit False must win'))
    result = module.run_experiment(config, profile, tmp_path, RecordingDocker(), repeat=1, compare_baseline=False)
    assert len(result.suite_dirs) == 1 and result.status == 'completed'






@pytest.mark.parametrize("reset_failure,legacy_policy,archive_failure", [(False, False, False), (True, False, False), (False, True, False), (False, False, True)])
def test_repeat_auto_discovery_and_fresh_confirmation_end_to_end(tmp_path, monkeypatch, reset_failure, legacy_policy, archive_failure):
    """Synthetic native executor; real orchestration, snapshots and comparison IO."""
    from copy import deepcopy
    from datetime import datetime, timezone
    from memory_bench_platform import profiling_experiment as module, deployment_run
    from memory_bench_platform.deployment_context import finalize_deployment_context
    from memory_bench_platform.flywheel.baseline import force_promote, promote_compare
    from memory_bench_platform.flywheel.compare import recompute_comparison, resolve_inputs
    from flywheel_fixtures import native_run, put
    from test_flywheel_compare import options
    config, raw = fixture_config(tmp_path)
    raw['combinations'] = raw['combinations'][:1]
    raw['combinations'][0]['memory_integration'] = 'backend_direct'
    raw['hardware_profile'] = 'arm237'
    raw['experiment'] = {'repeat': 4 if archive_failure else 3, 'state_policy': 'reset_each_run',
                         'comparison_policy': None if legacy_policy else options().policy()}
    raw['shared_memory_instances']['mem0-common']['preparation'] = {
        name: {'enabled': True, 'target': 'memory', 'command': [name]}
        for name in ('reset_before_run', 'state_probe')}
    config.write_text(yaml.safe_dump(raw))
    latency = [100]
    calls = []
    resets = []

    class Docker(RecordingDocker):
        def exec_json(self, container, command, **kwargs):
            if command[0] in ('reset_before_run', 'state_probe'):
                if command[0] == 'reset_before_run':
                    resets.append(True)
                    if reset_failure and len(resets) == 5:
                        return {'ok': False}
                return {'ok': True, 'state_digest': 'a' * 64}
            return super().exec_json(container, command, **kwargs)

    def invoke(argv, *, env, cwd):
        run_id = argv[argv.index('--run-id') + 1]
        calls.append(run_id)
        child = cwd / 'runs' / run_id
        source = native_run(tmp_path / 'fixtures' / run_id)
        protocol = deepcopy(json.loads((source / 'records/deployment_context.json').read_text())['protocol'])
        for path in source.rglob('*.json'):
            name = path.relative_to(source).as_posix()
            if name == 'records/deployment_context.json':
                continue
            value = json.loads(path.read_text().replace('"run-1"', json.dumps(run_id)))
            put(child, name, value)
        record = json.loads((child / 'run.json').read_text())
        record.update(started_at=datetime.now(timezone.utc).isoformat(),
                      ended_at=datetime.now(timezone.utc).isoformat(), memory_backend='mem0')
        put(child, 'run.json', record)
        timing = json.loads((child / 'records/step_results.json').read_text())
        timing[0]['duration_ms'] = latency[0]
        put(child, 'records/step_results.json', timing)
        finalize_deployment_context(child, execution_protocol=protocol)
        return 1 if archive_failure and len(calls) == 5 else 0

    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw:
                        deployment_run.run_deployment(*a, invoke=invoke, **kw))
    docker = Docker()
    initial = module.run_experiment(config, None, tmp_path, docker, compare_baseline=True)
    initial_data = json.loads((initial.archive_dir / 'experiment.json').read_text())
    assert initial.status == 'completed' and initial_data['comparison']['status'] == 'completed'
    first = json.loads((Path(initial_data['comparison']['directory']) / 'compare.json').read_text())
    assert first['combinations']['claw-common']['lookup_status'] == 'no_baseline'
    if legacy_policy:
        assert first['combinations']['claw-common']['policy_predeclared'] is False
        with pytest.raises(ValueError, match='policy'):
            force_promote([initial.archive_dir], cwd=tmp_path, directory=tmp_path / 'baselines', reason='not controlled')
        return
    baseline, = force_promote([initial.archive_dir], cwd=tmp_path, directory=tmp_path / 'baselines', reason='fixture reference')
    latency[0] = 80
    if archive_failure:
        from memory_bench_platform import result_analysis
        original_analysis = result_analysis.analyze_run
        failed_analysis = []
        def analyze(path):
            if len(calls) == 5 and not failed_analysis:
                failed_analysis.append(True)
                raise OSError('secondary archive error')
            return original_analysis(path)
        monkeypatch.setattr(result_analysis, 'analyze_run', analyze)
    discovery = module.run_experiment(config, None, tmp_path, docker, compare_baseline=True)
    discovered = json.loads((discovery.archive_dir / 'experiment.json').read_text())
    if archive_failure:
        with pytest.raises(ValueError, match='baseline_incomplete_runs'):
            force_promote([discovery.archive_dir], cwd=tmp_path, directory=tmp_path / 'baselines', reason='must reject unknown')
        assert discovered['attempts'][0]['failure_kind'] == 'unknown_failure'
        return
    if reset_failure:
        assert discovery.status == 'failed' and discovered['comparison']['verdict'] == 'regressed'
        compared = recompute_comparison(Path(discovered['comparison']['directory']))
        assert compared['combinations']['claw-common']['reliability_gate']['candidate'] == {
            'planned': 3, 'attempted': 3, 'completed': 2,
            'system_failures': 1, 'harness_failures': 0, 'unknown_failures': 0}
        assert len(calls) == 5 and json.loads(baseline.read_text())['history'] == []
        return
    assert discovered['comparison']['verdict'] == 'improved'
    comparison = Path(discovered['comparison']['directory'])
    confirmation = module.run_experiment(config, None, tmp_path, docker,
                                         compare_baseline=True, confirm_of=comparison)
    confirmed = json.loads((confirmation.archive_dir / 'experiment.json').read_text())
    assert confirmed['comparison']['verdict'] == 'improved'
    promoted = promote_compare(Path(confirmed['comparison']['directory']),
                               directory=tmp_path / 'baselines', combination=None, reason='fixture confirmation')
    assert promoted == baseline
    assert len(calls) == len(set(calls)) == 9
    assert len(resolve_inputs([confirmation.archive_dir], cwd=tmp_path)['claw-common'].attempts) == 3
    assert recompute_comparison(Path(confirmed['comparison']['directory']))['role'] == 'confirmation'
    import shutil
    replica = tmp_path / 'replica'
    shutil.copytree(tmp_path / 'runs', replica / 'runs')
    shutil.rmtree(tmp_path / 'runs')
    copied = replica / 'runs/experiments' / confirmation.archive_dir.name
    assert len(resolve_inputs([copied], cwd=replica)['claw-common'].attempts) == 3


def test_preflight_preserves_distinct_policies_for_distinct_combinations(tmp_path, monkeypatch):
    from copy import deepcopy
    from memory_bench_platform import profiling_experiment as module
    from test_flywheel_baseline import force
    from test_flywheel_compare import options
    config, profile = _files(tmp_path)
    first = _registry_for_experiment(tmp_path, config)
    template = deepcopy(json.loads(first.read_text())['current']['snapshots'][0])
    template['fingerprint']['workload']['topology']['agent'] = 'worker'
    force(tmp_path, template, tmp_path / 'baselines', prefix='worker', policy=options(quality_margin=.05).policy())
    raw = yaml.safe_load(config.read_text())
    second = dict(raw['combinations'][0], id='worker-common', agent='worker')
    raw['combinations'].append(second)
    config.write_text(yaml.safe_dump(raw))
    def run(*args, **kwargs):
        assert {k: p['quality_margin'] for k, p in kwargs['comparison_policies'].items()} == {
            'claw-common': .01, 'worker-common': .05}
        return _fake_run(tmp_path)(*args, **kwargs)
    monkeypatch.setattr(module, 'run_deployment', run)
    def compare(*args, **kwargs):
        raise ValueError('separate comparison outcome')
    monkeypatch.setattr(module, 'run_compare', compare)
    result = module.run_experiment(config, profile, tmp_path, RecordingDocker(), compare_baseline=True)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert result.status == 'completed' and data['comparison_policy'] is None
    assert data['policy_sha256'] is None and len(set(data['policy_sha256_by_combination'].values())) == 2


def test_ambiguous_registry_policy_rejected_before_candidate(tmp_path, monkeypatch):
    from copy import deepcopy
    from memory_bench_platform import profiling_experiment as module
    from memory_bench_platform.flywheel.schema import sha256_json
    from test_flywheel_baseline import force
    from test_flywheel_compare import options
    config, profile = _files(tmp_path)
    first = _registry_for_experiment(tmp_path, config)
    template = deepcopy(json.loads(first.read_text())['current']['snapshots'][0])
    template['protocol']['measurement']['configuration_sha256'] = 'b' * 64
    template['fingerprint']['workload']['protocol_sha256'] = sha256_json(template['protocol'])
    force(tmp_path, template, tmp_path / 'baselines', prefix='other-protocol', policy=options(quality_margin=.05).policy())
    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw: pytest.fail('ambiguous policy must not run'))
    with pytest.raises(ValueError, match='ambiguous_baseline_policy'):
        module.run_experiment(config, profile, tmp_path, RecordingDocker(), compare_baseline=True)


def test_replaced_deployment_is_not_used_or_removed_by_repeat(tmp_path, monkeypatch):
    from memory_bench_platform.deployment_lifecycle import deploy, undeploy
    module, config, profile, docker, events, _ = _repeated_native(tmp_path, monkeypatch)
    other = tmp_path / 'other.yaml'
    raw = yaml.safe_load(config.read_text()); raw['experiment']['state_policy'] = 'carry_over'
    other.write_text(yaml.safe_dump(raw))
    replaced = []
    run = module.run_deployment
    def replace_after_run(*args, **kwargs):
        rc = run(*args, **kwargs)
        if not replaced:
            replaced.append(True)
            undeploy('suite', tmp_path, docker)
            deploy(other, tmp_path, docker)
        return rc
    monkeypatch.setattr(module, 'run_deployment', replace_after_run)
    with pytest.raises(ValueError, match='deployment_changed'):
        module.run_experiment(config, profile, tmp_path, docker, cleanup_owned_deployment=True)
    assert len([e for e in events if isinstance(e, tuple)]) == 2
    assert Path(module.DeploymentStore(tmp_path).read('suite').config_path) == other


@pytest.mark.parametrize('signal_code', [130, -2])
def test_native_interrupt_return_code_stops_remaining_plan(tmp_path, monkeypatch, signal_code):
    from memory_bench_platform import deployment_run
    module, config, profile, docker, _, _ = _repeated_native(tmp_path, monkeypatch)
    calls = []
    def invoke(*args, **kwargs):
        calls.append(True)
        return signal_code
    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw:
                        deployment_run.run_deployment(*a, invoke=invoke, **kw))
    result = module.run_experiment(config, profile, tmp_path, docker)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert len(calls) == 1 and data['attempts'][0]['status'] == 'cancelled'
    assert all(a['status'] == 'planned' for a in data['attempts'][1:])


def test_keyboard_interrupt_survives_failed_post_probe(tmp_path, monkeypatch):
    module, config, profile, docker, events, _ = _repeated_native(tmp_path, monkeypatch, failure='interrupt')
    original = docker.exec_json
    def probe(container, command, **kwargs):
        if command == ['state_probe'] and any(isinstance(e, tuple) for e in events):
            return {'ok': False}
        return original(container, command, **kwargs)
    docker.exec_json = probe
    result = module.run_experiment(config, profile, tmp_path, docker)
    data = json.loads((result.archive_dir / 'experiment.json').read_text())
    assert len([e for e in events if isinstance(e, tuple)]) == 1
    assert data['attempts'][0]['status'] == 'cancelled'
    assert data['attempts'][0]['failure_kind'] == 'system_failure'
    assert all(a['status'] == 'planned' for a in data['attempts'][1:])


def test_missing_launcher_is_harness_failure_and_preserves_rest_of_plan(tmp_path, monkeypatch):
    from memory_bench_platform import deployment_run
    module, config, profile, docker, _, _ = _repeated_native(tmp_path, monkeypatch)
    def invoke(*args, **kwargs):
        raise FileNotFoundError('native executable missing')
    monkeypatch.setattr(module, 'run_deployment', lambda *a, **kw:
                        deployment_run.run_deployment(*a, invoke=invoke, **kw))
    with pytest.raises(FileNotFoundError):
        module.run_experiment(config, profile, tmp_path, docker)
    data = json.loads(next((tmp_path / 'runs/experiments').glob('*/experiment.json')).read_text())
    assert data['attempts'][0]['failure_kind'] == 'harness_failure'
    assert data['attempts'][0]['started_at'] and data['attempts'][0]['ended_at']
    assert all(a['status'] == 'planned' for a in data['attempts'][1:])


def test_missing_environment_is_recorded_before_native_run(tmp_path, monkeypatch):
    from memory_bench_platform import profiling_experiment as module
    config, _ = _files(tmp_path)
    raw = yaml.safe_load(config.read_text())
    raw['agents']['claw']['client']['environment_from'] = {'AGENT_PLACEHOLDER': 'TASK9_TEST_SOURCE'}
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setenv('TASK9_TEST_SOURCE', 'test')
    docker = RecordingDocker(); module.deploy(config, tmp_path, docker)
    monkeypatch.delenv('TASK9_TEST_SOURCE')
    with pytest.raises(KeyError):
        module.run_experiment(config, None, tmp_path, docker, repeat=2)
    data = json.loads(next((tmp_path / 'runs/experiments').glob('*/experiment.json')).read_text())
    first, second = data['attempts']
    assert first['status'] == 'failed' and first['failure_kind'] == 'harness_failure'
    assert first['started_at'] and first['ended_at']
    assert second['status'] == 'planned' and second['started_at'] is None


def test_experiment_reserves_future_round_ids_before_first_workload(tmp_path, monkeypatch):
    from types import SimpleNamespace
    module, config, profile, docker, events, _ = _repeated_native(tmp_path, monkeypatch)
    monkeypatch.setattr(module.uuid, 'uuid4', lambda: SimpleNamespace(hex='0' * 32))
    old = tmp_path / 'runs/experiment-0000000000000000-2-worker-common/records'
    old.mkdir(parents=True)
    (old / 'deployment_context.json').write_text('original')
    with pytest.raises((ValueError, FileExistsError)):
        module.run_experiment(config, profile, tmp_path, docker)
    assert not any(isinstance(e, tuple) for e in events)
    assert (old / 'deployment_context.json').read_text() == 'original'
