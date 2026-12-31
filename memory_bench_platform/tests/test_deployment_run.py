import json

import pytest
import yaml

from memory_bench_platform.deployment_lifecycle import deploy
from memory_bench_platform.deployment_run import run_deployment
from memory_bench_platform.deployment_store import DeploymentStore
from test_deployment_config import fixture_config
from test_deployment_lifecycle import RecordingDocker
from test_deployment_compose import pooled_fixture


def _successful_native(argv, *, env, cwd):
    run_id = argv[argv.index('--run-id') + 1]
    run_dir = cwd / 'runs' / run_id
    (run_dir / 'reports').mkdir(exist_ok=True)
    (run_dir / 'run.json').write_text(json.dumps({
        'run_id': run_id, 'source_id': argv[argv.index('--benchmark') + 1],
        'status': 'passed'}))
    (run_dir / 'reports/summary.json').write_text(json.dumps({
        'run_id': run_id, 'status': 'passed', 'case_total': 1,
        'case_passed': 1, 'case_failed': 0}))
    (run_dir / 'reports/case_results.json').write_text(json.dumps([
        {'case_id': 'case-1', 'passed': True}]))
    return 0


@pytest.mark.parametrize('shared', [True, False])
def test_run_deployment_routes_each_combination_and_summarizes(tmp_path, monkeypatch, shared):
    path, raw = fixture_config(tmp_path)
    raw["combinations"][0]["preparation"] = {
        "warmup": {"enabled": True, "target": "agent", "command": ["warmup"]},
    }
    from memory_bench_platform import deployment_run
    if not shared:
        raw.pop("shared_memory_instances")
        for combination in raw["combinations"]:
            combination.pop("memory_instance")
            combination["memory"] = "mem0"
    directories = []
    monkeypatch.setattr(deployment_run, "_configure_memory_usage",
                        lambda env, memory, state, group, directory: directories.append(directory))
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    monkeypatch.setenv("MEMORY_URL", "http://wrong.invalid")
    seen = []

    def invoke(argv, *, env, cwd):
        seen.append((argv, env.copy(), cwd))
        return _successful_native(argv, env=env, cwd=cwd)

    rc = run_deployment("suite", tmp_path, None, docker, invoke, owned_experiment=True)
    assert rc == 0
    assert directories == ([] if shared else [DeploymentStore(tmp_path).directory("suite")] * 2)
    lock = DeploymentStore(tmp_path)
    lock.acquire_lock("suite")
    lock.release_lock("suite")
    assert len(seen) == 2
    assert all("--sample-concurrency" not in argv and "--qa-concurrency" not in argv
               and "--judge-concurrency" not in argv for argv, _, _ in seen)
    assert seen[0][1]["MEMORY_URL"] == "http://127.0.0.1:28080"
    assert seen[0][1]["SERVICE_URL"] == "http://127.0.0.1:28080"
    assert "WORKER_URL" not in seen[0][1]
    assert seen[1][1]["WORKER_URL"] == "http://127.0.0.1:28080"
    assert "SERVICE_URL" not in seen[1][1]
    summaries = list((tmp_path / "runs").glob("suite-*/suite_summary.json"))
    assert len(summaries) == 1
    assert len(json.loads(summaries[0].read_text())["combinations"]) == 2


@pytest.mark.parametrize("benchmark", ["locomo", "longmemeval"])
def test_deployment_run_forwards_concurrency_per_combination(tmp_path, benchmark):
    path, raw = fixture_config(tmp_path)
    direct, plugin = raw["combinations"]
    direct["memory_integration"] = "backend_direct"
    direct["benchmark"] = benchmark
    direct["execution"] = {"sample_concurrency": 2, "qa_concurrency": 4, "judge_concurrency": 3}
    plugin["execution"] = {"judge_concurrency": 2}
    path.write_text(yaml.safe_dump(raw))

    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    seen = []

    def invoke(argv, *, env, cwd):
        assert "MEMORY_BENCH_DEPLOYED_SAMPLE_GATEWAYS" not in env
        seen.append(argv)
        return _successful_native(argv, env=env, cwd=cwd)

    assert run_deployment("suite", tmp_path, None, docker, invoke) == 0
    assert len(seen) == 2
    assert seen[0][-6:] == ["--sample-concurrency", "2", "--qa-concurrency", "4", "--judge-concurrency", "3"]
    assert "--sample-concurrency" not in seen[1]
    assert "--qa-concurrency" not in seen[1]
    assert seen[1][-2:] == ["--judge-concurrency", "2"]


def test_deployment_run_forwards_profile_to_each_child(tmp_path):
    path, raw = fixture_config(tmp_path)
    path.write_text(yaml.safe_dump(raw))
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({"schema": "profiling/1", "targets": ["memory"]}))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    seen = []
    run_deployment("suite", tmp_path, None, docker,
        lambda argv, *, env, cwd: seen.append((argv, env)) or _successful_native(argv, env=env, cwd=cwd), profiling_config=profile)
    assert len(seen) == 2
    assert all(argv[-2:] == ["--profiling-config", str(profile)] for argv, _ in seen)
    assert all(len(json.loads(env["MEMORY_BENCH_PROFILE_TARGETS"])) == 1 for _, env in seen)


def test_deployment_drift_blocks_profiled_child(tmp_path):
    path, raw = fixture_config(tmp_path)
    path.write_text(yaml.safe_dump(raw))
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({"schema": "profiling/1", "targets": ["memory"]}))
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    container = next(iter(state.restart_counts))
    docker.containers[container]["RestartCount"] = 1
    seen = []
    with pytest.raises(ValueError, match="not ready"):
        run_deployment("suite", tmp_path, None, docker,
                       lambda argv, *, env, cwd: seen.append(argv) or 0,
                       profiling_config=profile)
    assert seen == []


def test_repeat_proxy_collection_error_does_not_abort_workload(tmp_path, monkeypatch):
    path, raw = fixture_config(tmp_path)
    raw['combinations'] = raw['combinations'][:1]
    raw['memories']['mem0']['model_proxy'] = {
        'image': {'name': 'example/proxy:1'}, 'llm_base_url': 'http://model.invalid/v1',
        'llm_environment': 'LLM_BASE_URL'}
    raw['memories']['mem0']['environment_from'] = {'LLM_BASE_URL': 'TEST_LLM_BASE_URL'}
    monkeypatch.setenv('TEST_LLM_BASE_URL', 'http://model.invalid/v1')
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    seen = []
    # No audit directory: RecordingDocker cannot start the configured proxy.
    rc = run_deployment('suite', tmp_path, None, docker,
        lambda argv, *, env, cwd: seen.append(env) or _successful_native(argv, env=env, cwd=cwd),
        owned_experiment=True, usage_scope=tmp_path / 'experiment')
    assert rc == 0 and len(seen) == 1
    assert seen[0]['MEMORY_BENCH_TOKEN_PROXY_EXCLUSIVE'] == '0'


@pytest.mark.parametrize('interruption', ['keyboard', 130, -2])
@pytest.mark.parametrize('change', ['stopped', 'replaced', 'unhealthy'])
def test_interrupted_plugin_cleanup_preserves_system_failure(tmp_path, monkeypatch, interruption, change):
    from memory_bench_platform import deployment_plugins
    path, _ = fixture_config(tmp_path)
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    group = next(iter(state.containers))
    service = 'agent_claw_common'
    cid = state.containers[group][service]
    state.plugin_runtimes['claw-common'] = {
        'group': group, 'service': service, 'directory': str(tmp_path / 'plugin-runtime')}
    DeploymentStore(tmp_path).write_atomic(state)
    monkeypatch.setattr(deployment_plugins, 'runtime_issues', lambda _: [])
    monkeypatch.setattr(deployment_plugins, 'plugin_environment', lambda *args: {})

    def invoke(argv, *, env, cwd):
        child = cwd / 'runs' / argv[argv.index('--run-id') + 1]
        (child / 'run.json').write_text('{}')
        if change == 'stopped':
            docker.containers[cid]['State']['Running'] = False
        elif change == 'replaced':
            docker.containers[cid]['Id'] = 'replacement'
        else:
            docker.containers[cid]['State']['Health']['Status'] = 'unhealthy'
        if interruption == 'keyboard':
            raise KeyboardInterrupt
        return interruption

    assert run_deployment('suite', tmp_path, None, docker, invoke) == 130
    summary = json.loads(next((tmp_path / 'runs').glob('suite-*/suite_summary.json')).read_text())
    first, second = summary['attempts']
    assert first['status'] == 'cancelled'
    assert first['failure_kind'] == 'system_failure'
    assert first['reason'] == 'service_state_changed'
    assert second['status'] == 'planned' and second['started_at'] is None
    evidence = json.loads((tmp_path / 'runs' / first['run_id'] / 'run.json').read_text())[
        'environment']['experiment_evidence']
    assert evidence['failure_kind'] == 'system_failure'
    assert evidence['reason'] == 'service_state_changed' and evidence['state_verified'] is False


def test_shared_second_agent_warmup_targets_its_own_container(tmp_path):
    path, raw = fixture_config(tmp_path)
    raw["combinations"][1]["preparation"] = {"warmup": {"enabled": True, "target": "agent", "command": ["warmup"]}}
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    docker.exec_calls.clear()
    assert run_deployment("suite", tmp_path, "worker-common", docker,
                          _successful_native) == 0
    warmup_calls = [container for container, command in docker.exec_calls if command == ["warmup"]]
    assert len(warmup_calls) == 1
    assert warmup_calls[0].endswith("agent_worker_common")


@pytest.mark.parametrize("pooled", [False, True])
def test_managed_openclaw_ignores_standalone_session_sources(tmp_path, monkeypatch, pooled):
    path, raw = (pooled_fixture if pooled else fixture_config)(tmp_path)
    if not pooled:
        raw["combinations"][0]["memory_integration"] = "backend_direct"
        path.write_text(yaml.safe_dump(raw))
    else:
        upstreams = [f"http://agent_claw_common_{n}:8080" for n in range(1, 4)]
        monkeypatch.setattr("memory_bench_platform.deployment_lifecycle._pool_status",
                            lambda url: {"upstreams": upstreams, "assignments": {}, "request_counts": {}})
    monkeypatch.setenv("OPENCLAW_STATE_DIR", "unrelated")
    monkeypatch.setenv("OPENCLAW_SESSION_JSONL", "unrelated.jsonl")
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)

    def invoke(argv, *, env, cwd):
        assert env["OPENCLAW_STATE_DIR"] == ""
        assert "OPENCLAW_SESSION_JSONL" not in env
        return _successful_native(argv, env=env, cwd=cwd)

    assert run_deployment("suite", tmp_path, "claw-common", docker, invoke) == 0


def test_pooled_run_uses_pool_url_and_detects_restart(tmp_path, monkeypatch):
    path, _ = pooled_fixture(tmp_path)
    upstreams = [f"http://agent_claw_common_{n}:8080" for n in range(1, 4)]
    monkeypatch.setattr("memory_bench_platform.deployment_lifecycle._pool_status",
                        lambda url: {"upstreams": upstreams, "assignments": {}, "request_counts": {}})
    docker = RecordingDocker()
    state = deploy(path, tmp_path, docker)
    seen = []
    released = []
    release_lock = DeploymentStore.release_lock

    def record_release(store, name):
        released.append(name)
        release_lock(store, name)

    monkeypatch.setattr(DeploymentStore, "release_lock", record_release)

    def invoke(argv, *, env, cwd):
        seen.append(env.copy())
        return _successful_native(argv, env=env, cwd=cwd)

    assert run_deployment("suite", tmp_path, "claw-common", docker, invoke) == 0
    assert seen[0]["OPENCLAW_GATEWAY_URL"] == "http://127.0.0.1:49789"
    assert seen[0]["OPENCLAW_TRANSPORT"] == "http"
    assert seen[0]["OPENCLAW_POOL_ENABLED"] == "1"
    assert seen[0]["OPENCLAW_POOL_ROUTE_PREFIX"].endswith(":claw-common")
    assert released == ["suite"]

    cid = state.containers[next(iter(state.projects))]["gateway_pool_claw_common"]

    def restart(argv, *, env, cwd):
        docker.containers[cid]["RestartCount"] = 1
        return 0

    assert run_deployment("suite", tmp_path, "claw-common", docker, restart) == 1


def test_pooled_run_imports_cannot_override_mandatory_routing(tmp_path, monkeypatch):
    path, raw = pooled_fixture(tmp_path)
    raw["agents"]["claw"]["client"]["environment_from"] = {
        "OPENCLAW_POOL_ENABLED": "HOST_POOL_ENABLED", "OPENCLAW_TRANSPORT": "HOST_TRANSPORT",
        "OPENCLAW_GATEWAY_URL": "HOST_GATEWAY_URL"}
    path.write_text(yaml.safe_dump(raw))
    monkeypatch.setenv("HOST_POOL_ENABLED", "0")
    monkeypatch.setenv("HOST_TRANSPORT", "cli")
    monkeypatch.setenv("HOST_GATEWAY_URL", "http://wrong.invalid")
    upstreams = [f"http://agent_claw_common_{n}:8080" for n in range(1, 4)]
    monkeypatch.setattr("memory_bench_platform.deployment_lifecycle._pool_status",
                        lambda url: {"upstreams": upstreams, "assignments": {}, "request_counts": {}})
    docker = RecordingDocker()
    deploy(path, tmp_path, docker)
    seen = []
    assert run_deployment("suite", tmp_path, "claw-common", docker,
                          lambda argv, *, env, cwd: seen.append(env.copy()) or _successful_native(argv, env=env, cwd=cwd)) == 0
    assert seen[0]["OPENCLAW_POOL_ENABLED"] == "1"
    assert seen[0]["OPENCLAW_TRANSPORT"] == "http"
    assert seen[0]["OPENCLAW_GATEWAY_URL"] == "http://127.0.0.1:49789"


@pytest.mark.parametrize('policy,changed,failed', [
    ('reset_each_run', False, False), ('read_only_seeded',False,False),
    ('read_only_seeded',True,False), ('reset_each_run',False,True), ('carry_over',False,False),
])
def test_experiment_state_order_and_final_evidence(tmp_path, monkeypatch, policy, changed, failed):
    path, raw = fixture_config(tmp_path)
    raw['hardware_profile']='arm237'
    raw['experiment']={'state_policy':policy}
    prep=raw['shared_memory_instances']['mem0-common'].setdefault('preparation',{})
    for name in ('reset_before_run','state_probe'):
        prep[name]={'enabled':True,'target':'memory','command':[name]}
    raw['combinations'][0]['preparation']={'warmup':{'enabled':True,'target':'memory','command':['warmup']}}
    path.write_text(yaml.safe_dump(raw))
    events=[]
    class Docker(RecordingDocker):
        def exec_json(self, container, command, **kwargs):
            if command[0] in ('reset_before_run','state_probe','warmup'):
                events.append(command[0])
                if failed and command[0]=='reset_before_run': return {'ok':False,'secret':'private'}
                return {'ok':True,'state_digest': ('b' if changed and 'run' in events else 'a')*64,'secret':'private'}
            return super().exec_json(container,command,**kwargs)
    docker=Docker(); deploy(path,tmp_path,docker)
    analyzed=[]
    monkeypatch.setattr('memory_bench_platform.result_analysis.analyze_run',lambda p: analyzed.append(p))
    def invoke(argv, *,env,cwd):
        run_id=argv[argv.index('--run-id')+1]; run_dir=cwd/'runs'/run_id
        context=json.loads((run_dir/'records'/'deployment_context.json').read_text())
        assert context['protocol_status']=='planned'
        assert argv[argv.index('--hardware-profile')+1]=='arm237'
        assert 'private' not in json.dumps(context)
        assert 'round' not in context['protocol']['state']
        (run_dir/'run.json').write_text(json.dumps({'environment':{}}))
        (run_dir/'reports').mkdir(); (run_dir/'reports'/'summary.json').write_text('{}')
        (run_dir/'reports'/'case_results.json').write_text('[]')
        events.append('run')
        return 0
    rc=run_deployment('suite',tmp_path,'claw-common',docker,invoke)
    assert rc == (1 if failed or changed and policy=='read_only_seeded' else 0)
    summary=json.loads(next((tmp_path/'runs').glob('*/suite_summary.json')).read_text())
    record=summary['combinations'][0]
    evidence=record['experiment_evidence']
    assert evidence['state_verified'] is (policy!='carry_over' and not failed and not changed)
    assert 'private' not in json.dumps(record)
    if failed:
        assert evidence['failure_kind']=='system_failure'; assert 'run' not in events
    elif policy=='reset_each_run':
        assert events==['reset_before_run','state_probe','warmup','state_probe','run','state_probe']
    elif policy=='read_only_seeded':
        assert events==['state_probe','warmup','state_probe','run','state_probe']
    else:
        assert events==['warmup','run']
    if not failed: assert len(analyzed)==1


def test_review_incomplete_native_archive_does_not_abort_remaining_combinations(tmp_path):
    path,_=fixture_config(tmp_path); docker=RecordingDocker(); deploy(path,tmp_path,docker)
    calls=[]
    def invoke(argv,*,env,cwd):
        calls.append(argv)
        run_dir=cwd/'runs'/argv[argv.index('--run-id')+1]
        (run_dir/'run.json').write_text('{"environment":{}}')
        (run_dir/'reports').mkdir(); (run_dir/'reports'/'summary.json').write_text('{}')
        return 1
    assert run_deployment('suite',tmp_path,None,docker,invoke)==1
    assert len(calls)==2
    summary=json.loads(next((tmp_path/'runs').glob('*/suite_summary.json')).read_text())
    # A secondary archive error must not erase the native unknown failure.
    assert all(c['experiment_evidence']['failure_kind']=='unknown_failure' for c in summary['combinations'])


def test_owned_proxy_audit_uses_memory_mount_and_respects_explicit_source(tmp_path):
    from types import SimpleNamespace

    from memory_bench_platform.deployment_config import Mount
    from memory_bench_platform.deployment_run import _configure_memory_usage
    memory = SimpleNamespace(skill="jiuwenmemory", model_proxy=None, state_mounts=[
        Mount(target="/data"),
        Mount(target="/tmp/workload-usage", host_visible=True, token_proxy_audit=True),
    ])
    group = SimpleNamespace(project_key="jiuwen")
    env = {}
    _configure_memory_usage(env, memory, None, group, tmp_path)
    assert env["MEMORY_BENCH_MEMORY_TOKEN_SOURCE"] == "model_proxy"
    assert env["MEMORY_BENCH_TOKEN_PROXY_EXCLUSIVE"] == "1"
    assert env["MEMORY_BENCH_TOKEN_PROXY_AUDIT_DIR"] == str(
        tmp_path / "jiuwen/state/memory/1/audit"
    )

    for explicit in ({"MEMORY_BENCH_MEMORY_TOKEN_SOURCE": "native"},
                     {"MEMORY_BENCH_TOKEN_USAGE": "0"}):
        options = explicit.copy()
        _configure_memory_usage(options, memory, None, group, tmp_path)
        assert options == explicit


@pytest.mark.parametrize('policy', ['reset_each_run', 'read_only_seeded'])
@pytest.mark.parametrize('probe_failure', [False, True])
def test_state_is_checked_after_warmup_before_invoking_child(tmp_path, policy, probe_failure):
    path, raw = fixture_config(tmp_path)
    raw['experiment'] = {'state_policy': policy}
    raw['shared_memory_instances']['mem0-common']['preparation'] = {
        name: {'enabled': True, 'target': 'memory', 'command': [name]}
        for name in ('reset_before_run', 'state_probe')
    }
    raw['combinations'][0]['preparation'] = {
        'warmup': {'enabled': True, 'target': 'memory', 'command': ['warmup']}}
    path.write_text(yaml.safe_dump(raw))
    events = []

    class Docker(RecordingDocker):
        def exec_json(self, container, command, **kwargs):
            if command[0] in ('reset_before_run', 'state_probe', 'warmup'):
                events.append(command[0])
                if command == ['state_probe'] and 'warmup' in events:
                    if probe_failure:
                        return {'ok': False, 'secret': 'private'}
                    return {'ok': True, 'state_digest': 'b' * 64}
                return {'ok': True, 'state_digest': 'a' * 64}
            return super().exec_json(container, command, **kwargs)

    docker = Docker()
    deploy(path, tmp_path, docker)
    invoked = []
    assert run_deployment('suite', tmp_path, 'claw-common', docker,
        lambda *args, **kwargs: invoked.append(True) or 0) == 1
    assert invoked == []
    summary = json.loads(next((tmp_path / 'runs').glob('*/suite_summary.json')).read_text())
    record = summary['combinations'][0]
    evidence = record['experiment_evidence']
    assert evidence['failure_kind'] == 'system_failure'
    assert evidence['state_verified'] is False
    assert evidence['reason'] == ('state_preparation_failed' if probe_failure else 'pre_run_state_changed')
    assert evidence['state_digest'] == 'a' * 64
    context = json.loads((tmp_path / 'runs' / record['run_id'] / 'records' / 'deployment_context.json').read_text())
    assert context['protocol_status'] == 'planned'
    assert context['preparation_result']['state_verified'] is False
    assert 'private' not in json.dumps(summary)


def test_single_suite_manifest_keeps_round_and_complete_failure_denominator(tmp_path):
    from memory_bench_platform.flywheel.compare import resolve_inputs, compare_groups, CompareOptions
    from memory_bench_platform.flywheel.schema import validate_definition
    from memory_bench_platform.deployment_run import planned_attempt
    suite = tmp_path / 'runs/suite-synthetic'; suite.mkdir(parents=True)
    rows = [planned_attempt('r2-failed', 'combo', 2), planned_attempt('r2-pending', 'other', 2)]
    rows[0].update(status='failed', failure_kind='system_failure',
                   started_at='2026-01-01T00:00:00Z', ended_at='2026-01-01T00:00:01Z')
    for row in rows: validate_definition(row, 'deployment-context.schema.json', 'attempt')
    (suite / 'suite_summary.json').write_text(json.dumps({
        'schema': 'deployment-suite/2', 'attempts': rows,
        'combinations': [{'combination': r['combination'], 'run_id': r['run_id'],
                          'status': 'failed' if r['status'] == 'failed' else 'pending'} for r in rows]}))
    groups = resolve_inputs([suite], cwd=tmp_path)
    assert groups['combo'].planned_count == 1
    assert groups['combo'].attempts[0]['round'] == 2
    result = compare_groups(groups, groups, options=CompareOptions())
    assert result['combinations']['combo']['reliability_gate']['candidate']['system_failures'] == 1
    assert result['combinations']['other']['reliability_gate']['candidate']['attempted'] == 0


@pytest.mark.parametrize('bad', ['duplicate_id', 'mixed_rounds'])
def test_deployment_rejects_inconsistent_attempt_plan_before_child(tmp_path, bad):
    from memory_bench_platform.deployment_run import planned_attempt, run_deployment
    from memory_bench_platform.deployment_lifecycle import deploy
    path, _ = fixture_config(tmp_path); docker = RecordingDocker(); deploy(path, tmp_path, docker)
    rows = [planned_attempt('first', 'claw-common', 1), planned_attempt('second', 'worker-common', 1)]
    if bad == 'duplicate_id': rows[1]['run_id'] = 'first'
    else: rows[1]['round'] = 2
    with pytest.raises(ValueError, match='attempt_plan'):
        run_deployment('suite', tmp_path, None, docker, attempts=rows,
                       invoke=lambda *a, **kw: pytest.fail('invalid plan must not start'))


def test_suite_freezes_policy_for_attempt_without_run_directory(tmp_path):
    from memory_bench_platform.flywheel.compare import resolve_inputs
    from memory_bench_platform.deployment_run import run_deployment
    from memory_bench_platform.deployment_lifecycle import deploy
    from test_flywheel_compare import options
    path, raw = fixture_config(tmp_path)
    raw['experiment'] = {'comparison_policy': options().policy(), 'state_policy': 'reset_each_run'}
    path.write_text(yaml.safe_dump(raw))
    docker = RecordingDocker(); deploy(path, tmp_path, docker)
    assert run_deployment('suite', tmp_path, None, docker) == 1
    suite = next((tmp_path / 'runs').glob('suite-*/suite_summary.json')).parent
    groups = resolve_inputs([suite], cwd=tmp_path)
    assert {g.comparison_policy['quality_margin'] for g in groups.values()} == {.01}
    assert all(g.attempts[0]['failure_kind'] == 'system_failure' for g in groups.values())


def test_suite_remains_readable_while_attempt_is_running(tmp_path):
    from memory_bench_platform.deployment_run import run_deployment
    from memory_bench_platform.deployment_lifecycle import deploy
    from memory_bench_platform.flywheel.compare import resolve_inputs
    path, _ = fixture_config(tmp_path); docker = RecordingDocker(); deploy(path, tmp_path, docker)
    def invoke(argv, *, env, cwd):
        suite = next((cwd / 'runs').glob('suite-*/suite_summary.json')).parent
        groups = resolve_inputs([suite], cwd=cwd)
        run_id = argv[argv.index('--run-id') + 1]
        assert next(a for g in groups.values() for a in g.attempts if a['run_id'] == run_id)['status'] == 'running'
        return _successful_native(argv, env=env, cwd=cwd)
    assert run_deployment('suite', tmp_path, None, docker, invoke=invoke) == 0


@pytest.mark.parametrize('collision', ['directory', 'symlink'])
def test_attempt_plan_never_overwrites_existing_run(tmp_path, collision):
    from memory_bench_platform.deployment_run import planned_attempt
    path, _ = fixture_config(tmp_path); docker = RecordingDocker(); deploy(path, tmp_path, docker)
    target = tmp_path / 'outside'; target.mkdir()
    old = tmp_path / 'runs/old'; old.parent.mkdir()
    if collision == 'symlink': old.symlink_to(target, target_is_directory=True)
    else: old.mkdir()
    context = old / 'records/deployment_context.json'; context.parent.mkdir()
    context.write_text('original evidence')
    rows = [planned_attempt('new', 'claw-common', 1), planned_attempt('old', 'worker-common', 1)]
    with pytest.raises((ValueError, FileExistsError)):
        run_deployment('suite', tmp_path, None, docker, attempts=rows,
                       invoke=lambda *a, **kw: pytest.fail('all IDs must be reserved before any child'))
    assert context.read_text() == 'original evidence'
    assert not (tmp_path / 'runs/new').exists()
