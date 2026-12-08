import importlib.util
import io
import json
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('hindsight_runner', ROOT/'skills/memories/hindsight/scripts/run_operation.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def invoke(action, inputs, replies, env=None):
    calls = []
    def opener(req, timeout):
        calls.append(req)
        return io.BytesIO(json.dumps(dict(replies[len(calls)-1], **({'bank_id':runner.identifier('run:sample'), 'success':True} if action=='ingest' else {'bank_id':runner.identifier('run:sample'), 'operation_id':'native-task'} if action=='status' else {}))).encode())
    result = runner.run_operation({'action': action, 'task_id': 'task', 'inputs': {'scope_id': 'run:sample', **inputs}}, environ=env or {}, urlopen=opener)
    return result, calls


def op():
    return {'scope_id': 'run:sample', 'bank_id': runner.identifier('run:sample'), 'task_id': 'native-task', 'session_id': 'doc'}


def test_ingest_preserves_content_timestamp_and_native_id():
    result, calls = invoke('ingest', {'content': 'Alice: I live in Paris.', 'event_id': 'session1', 'timestamp': '1:56 pm on 8 May, 2023'}, [{'async': True, 'operation_id': 'native-task'}], {'HINDSIGHT_API_KEY': 'secret'})
    assert result['state'] == 'accepted'
    body = json.loads(calls[0].data)
    assert body['items'][0]['content'] == 'Alice: I live in Paris.'
    assert body['items'][0]['timestamp'] == '2023-05-08T13:56:00+00:00'
    assert result['operation']['task_id'] == 'native-task'
    assert calls[0].get_header('Authorization') == 'Bearer secret'


@pytest.mark.parametrize('state,expected', [('pending','running'),('processing','running'),('failed','failed'),('cancelled','failed')])
def test_native_task_state(state, expected):
    result, calls = invoke('status', {'operation': op()}, [{'status': state}])
    assert result['state'] == expected and len(calls) == 1


@pytest.mark.parametrize('state,expected', [('processing','running'),('completed','completed'),('failed','failed'),('cancelled','failed')])
def test_waits_for_consolidation(state, expected):
    result, _ = invoke('status', {'operation': op()}, [{'status':'completed'}, {'operations':[{'status':state,'task_type':'consolidation'}]}])
    assert result['state'] == expected


def test_operation_list_pagination():
    result, calls = invoke('status', {'operation':op()}, [{'status':'completed'}, {'operations':[{'status':'completed'}]*100}, {'operations':[{'status':'processing'}]}])
    assert result['state'] == 'running' and 'offset=100' in calls[-1].full_url


def test_scope_mismatch_rejected_before_http():
    result, calls = invoke('status', {'operation':{**op(),'bank_id':'other'}}, [])
    assert result['state'] == 'failed' and not calls


@pytest.mark.parametrize('reply', [{}, {'async':False}, {'async':True,'operation_id':None}])
def test_invalid_retain_not_success(reply):
    result, _ = invoke('ingest', {'content':'history'}, [reply])
    assert result['state'] == 'failed'


def test_empty_recall_and_ranked_limit():
    result, _ = invoke('recall', {'query':'Where?'}, [{'results':[]}])
    assert result['state']=='completed' and result['output']['evidence_text']==''
    result, calls = invoke('recall', {'query':'Where?','node_limit':1}, [{'results':[{'text':'Paris'},{'text':'London'}]}])
    assert result['output']['evidence_text']=='Paris'
    assert json.loads(calls[0].data) == {'query': 'Where?'}


@pytest.mark.parametrize('reply', [{}, {'results':None}, {'results':[{}]}, {'results':[{'text':''}]}])
def test_malformed_recall_is_failure(reply):
    result, _ = invoke('recall', {'query':'Where?'}, [reply])
    assert result['state']=='failed'


@pytest.mark.parametrize('limit', [0, -1, None, True, 1.5, 1001])
def test_invalid_limit_no_request(limit):
    result, calls = invoke('recall', {'query':'Where?', 'node_limit':limit}, [])
    assert result['state']=='failed' and not calls


def test_no_redirect_or_write_retry():
    assert runner.NoRedirect().redirect_request(None,None,302,'',{},'https://other') is None
    calls=[]
    def fail(*a, **kw):
        calls.append(1)
        raise RuntimeError('secret')
    result=runner.run_operation({'action':'ingest','task_id':'x','inputs':{'scope_id':'a','content':'history'}},environ={},urlopen=fail)
    assert len(calls)==1 and 'secret' not in json.dumps(result)


def test_framework_composes_ingest_wait_without_flush():
    from memory_bench_platform.benchmark_scenario import BenchmarkScenario, RunBinding
    from memory_bench_platform.composer import compose_run_plan
    from memory_bench_platform.integration import get_memory_manifest
    scenario=BenchmarkScenario.model_validate(json.loads((ROOT/'tests/golden/multi_checkpoint_scenario.json').read_text()))
    plan=compose_run_plan(scenario,RunBinding(benchmark_id=scenario.benchmark_id,agent_id='openclaw',memory_id='hindsight',memory_integration='backend_direct',run_id='test'),{'memory':get_memory_manifest('hindsight').capabilities})
    setup=[s for s in plan['steps'] if s['case_id'].endswith('stage-1-setup')]
    assert [s['operator_kind'] for s in setup]==['memory','poll']
    assert all(s['depends_on']==[setup[i-1]['step_id']] for i,s in enumerate(setup) if i)


def test_evidence_uses_real_paragraph_separator():
    result, _ = invoke('recall', {'query':'Where?'}, [{'results':[{'text':'Paris'},{'text':'London'}]}])
    assert result['output']['evidence_text']=='Paris\n\nLondon'


@pytest.mark.parametrize('limit_key', [None, 'node_limit', 'top_k'])
def test_recall_includes_remaining_native_chunks_only_without_a_fact_limit(limit_key):
    rows = [
        {'text': 'first fact', 'chunk_id': 'c1'},
        {'text': 'second fact', 'chunk_id': 'c1'},
    ]
    reply = {'results': rows, 'chunks': {
        'c1': {'text': 'linked paragraph'},
        'c3': {'text': 'first extra paragraph'},
        'c2': {'text': 'second extra paragraph'},
    }}
    inputs = {'query': 'question'}
    if limit_key is not None:
        inputs[limit_key] = 1
    result, _ = invoke('recall', inputs, [reply], {'HINDSIGHT_RECALL_INCLUDE_CHUNKS': 'true'})

    assert result['status'] == 'ok'
    output = result['output']
    evidence = output['evidence_text']
    assert evidence.count('linked paragraph') == 1
    if limit_key is None:
        assert output['memories'] == rows
        assert evidence.index('second fact') < evidence.index('first extra paragraph')
        assert evidence.index('first extra paragraph') < evidence.index('second extra paragraph')
    else:
        assert output['memories'] == rows[:1]
        assert 'second fact' not in evidence
        assert 'extra paragraph' not in evidence


def test_recall_accepts_native_chunks_only_with_zero_fact_budget():
    result, calls = invoke('recall', {'query': 'question'}, [{
        'results': [], 'chunks': {'c1': {'text': 'original paragraph'}},
    }], {
        'HINDSIGHT_RECALL_INCLUDE_CHUNKS': 'true',
        'HINDSIGHT_RECALL_MAX_TOKENS': '0',
        'HINDSIGHT_RECALL_MAX_CHUNK_TOKENS': '120',
    })

    assert result['status'] == 'ok'
    assert json.loads(calls[0].data) == {
        'query': 'question', 'max_tokens': 0,
        'include': {'chunks': {'max_tokens': 120}, 'entities': None},
    }
    assert result['output']['memories'] == []
    assert result['output']['selected_count'] == 0
    assert 'original paragraph' in result['output']['evidence_text']


@pytest.mark.parametrize('chunks,budget,limits', [
    ('false', '0', {}),
    ('true', '-1', {}),
    ('true', '0', {'node_limit': 1}),
])
def test_recall_rejects_incompatible_fact_budget(chunks, budget, limits):
    result, calls = invoke('recall', {'query': 'question', **limits}, [], {
        'HINDSIGHT_RECALL_INCLUDE_CHUNKS': chunks,
        'HINDSIGHT_RECALL_MAX_TOKENS': budget,
    })

    assert result['status'] == 'failed'
    assert result['error']['code'] == 'ValueError'
    assert not calls


def test_recall_does_not_forward_checkpoint_time():
    inputs = {'query': 'question', 'evaluation_at': '2023-05-08T13:56:00+08:00'}
    result, calls = invoke('recall', inputs, [{'results': []}])

    assert result['status'] == 'ok'
    assert json.loads(calls[0].data) == {'query': 'question'}


def test_locomo_hindsight_example_uses_native_recall_defaults():
    from memory_bench_platform.benchmark_scenario import BenchmarkScenario, RunBinding
    from memory_bench_platform.composer import compose_run_plan
    from memory_bench_platform.integration import get_memory_manifest
    from skills.benchmarks.locomo.scripts.build_scenario import build_scenario

    scenario = BenchmarkScenario.model_validate(build_scenario(ROOT / 'tests/fixtures/locomo_minimal.json'))
    binding = RunBinding(
        benchmark_id='locomo', agent_id='openclaw', memory_id='hindsight',
        memory_integration='backend_direct', run_id='test',
    )
    plan = compose_run_plan(scenario, binding, {'memory': get_memory_manifest('hindsight').capabilities})
    recall = next(step['inputs'] for step in plan['steps'] if step['inputs'].get('action') == 'recall')
    assert recall['evaluation_at'] is None
    case = next(case for case in plan['cases'] if case['reference'].get('question_date'))
    assert case['reference']['question_date'] == '2023-05-01'
    env_file = ROOT.parent / 'examples/hindsight-openclaw/.env.example'
    settings = dict(line.split('=', 1) for line in env_file.read_text().splitlines()
                    if line.startswith('HINDSIGHT_RECALL_'))
    result, calls = invoke('recall', recall, [{'results': [], 'chunks': {}}], settings)

    assert result['status'] == 'ok'
    assert json.loads(calls[0].data) == {'query': recall['query']}
    assert result['output']['node_limit'] is None


def test_native_recall_and_amb_context():
    rows = [{'id': str(i), 'text': f'fact{i}', 'chunk_id': 'c1'} for i in range(18)]
    reply = {'results': rows, 'chunks': {'c1': {'text': 'source paragraph'}}}
    default, calls = invoke('recall', {'query': 'question'}, [reply])
    assert json.loads(calls[0].data) == {'query': 'question'}
    assert default['output']['selected_count'] == 18
    assert default['output']['evidence_text'].splitlines()[-1] == 'fact17'

    settings = {'HINDSIGHT_RECALL_BUDGET': 'high', 'HINDSIGHT_RECALL_MAX_TOKENS': '32768',
                'HINDSIGHT_RECALL_INCLUDE_CHUNKS': 'true', 'HINDSIGHT_RECALL_MAX_CHUNK_TOKENS': '16384'}
    result, calls = invoke('recall', {'query': 'question', 'node_limit': 5}, [reply], settings)
    assert json.loads(calls[0].data) == {
        'query': 'question', 'budget': 'high', 'max_tokens': 32768,
        'include': {'chunks': {'max_tokens': 16384}, 'entities': None}}
    output = result['output']
    assert (output['returned_count'], output['selected_count']) == (18, 5)
    assert output['evidence_text'].count('source paragraph') == 1
    assert '## Memory 5' in output['evidence_text'] and 'fact5' not in output['evidence_text']
