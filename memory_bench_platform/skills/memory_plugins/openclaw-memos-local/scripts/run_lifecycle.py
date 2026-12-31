"""Official MemOS Local 2.0.8, exclusive serial runtime, native lightweight mode.

The official memory_search.enabled flag is not implemented in this release:
native recall remains active during ingest. QA allows automatic recall, explicit search, and detail lookup.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agents/openclaw/scripts"))
import openclaw_sessions

PLUGIN = 'memos-local-plugin'
VERSION = '2.0.8'
QA_READ_ONLY_TOOLS = ('memos_search', 'memos_get')
DETAIL_DISCLOSURE = {
    'implementation': 'official_memos_auto_recall_search_and_get',
    'allowed_tools': list(QA_READ_ONLY_TOOLS),
    'official_source': 'unchanged',
}


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with open(temp, 'w', opener=lambda p, flags: os.open(p, flags, 0o600)) as out:
        os.chmod(temp, 0o600)
        json.dump(value, out, ensure_ascii=False, indent=2)
    temp.replace(path)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def db_snapshot(path):
    if not path.exists():
        return {'counts': {}, 'add_id': 0, 'retry_count': 0}
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        counts = {table: db.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                  for table in ('traces', 'episodes', 'policies', 'world_model', 'skills') if table in tables}
        add_id = db.execute("SELECT coalesce(max(id),0) FROM api_logs WHERE tool_name='memory_add'").fetchone()[0]
        retry_count = db.execute('SELECT count(*) FROM embedding_retry_queue WHERE status != \'succeeded\'').fetchone()[0] if 'embedding_retry_queue' in tables else 0
        return {'counts': counts, 'add_id': add_id, 'retry_count': retry_count}


def capture_receipt(path, after_id, session_key):
    if not path.exists():
        return None
    session_id = 'openclaw::main::' + session_key
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5) as db:
        rows = db.execute("SELECT id,input_json,output_json,success FROM api_logs WHERE tool_name='memory_add' AND id>? ORDER BY id", (after_id,)).fetchall()
    matching = []
    for row_id, inp, out, success in rows:
        inp, out = json.loads(inp), json.loads(out)
        if inp.get('sessionId') == session_id:
            if not success or out.get('warnings'):
                raise RuntimeError('Native capture reported warnings/failure; inspect receipt database')
            matching.append({'id': row_id, 'input': inp, 'output': out})
    if len(matching) > 1:
        raise RuntimeError('Multiple capture receipts; this adapter requires one native lightweight turn')
    return matching[0] if matching else None


def recall_receipt(text, allow_recall_failure=False):
    # Original plugin prints a compact completion line even when structured
    # logger fields are omitted by the host. Exclusive serial window required.
    if any(marker in text for marker in ('memos.onTurnEnd.failed', 'closeSession.flush_failed')):
        raise RuntimeError('Official MemOS hook failed or timed out')
    failures = [marker for marker in ('memos.onTurnStart.failed', 'memos.onTurnStart.soft_timeout', 'memos.onTurnStart.late_failure') if marker in text]
    if failures and not allow_recall_failure:
        raise RuntimeError('Official MemOS hook failed or timed out')
    hits = re.findall(r'memos\.onTurnStart returned hits=(\d+) durationMs=[\d.]+ contextChars=(\d+) injected=(yes|no) truncated=(yes|no) softTimedOut=(yes|no)', text)
    if len(hits) > 1:
        raise RuntimeError('Multiple recall receipts in exclusive request window')
    if not hits:
        return {'recall_verified': False, 'errors': failures} if failures else None
    count, chars, injected, truncated, timed_out = hits[0]
    if timed_out != 'no' and not allow_recall_failure:
        raise RuntimeError('Native recall soft timeout; late results are not valid injection')
    result = {'hits': int(count), 'context_chars': int(chars), 'injected': injected == 'yes', 'truncated': truncated == 'yes', 'soft_timed_out': timed_out != 'no'}
    if failures or timed_out != 'no':
        result.update(recall_verified=False, errors=failures)
    return result


def container_logs(name, since, allow_recall_failure=False):
    p = subprocess.run(['docker', 'logs', '--since', str(since), name], capture_output=True, text=True, check=True, timeout=15)
    text = p.stdout + '\n' + p.stderr
    # Check each source independently: duplicate receipts or failures in either
    # source must not be hidden by merging. Always inspect the file window.
    console_recall = recall_receipt(text, allow_recall_failure)
    script = r"""
const fs=require('node:fs');const since=Number(process.argv[1])*1000;
const dir='/tmp/openclaw';
if(fs.existsSync(dir))for(const file of fs.readdirSync(dir).filter(n=>/^openclaw-.*\.log$/.test(n))){
 for(const line of fs.readFileSync(dir+'/'+file,'utf8').split('\n')){
  let row;try{row=JSON.parse(line);}catch{continue;}
  const stamp=Date.parse(row.time??row._meta?.date);
  const message=row.message??row['1'];
  if(Number.isFinite(stamp)&&stamp>=since&&typeof message==='string'&&
     (message.startsWith('memos.')||message.includes('closeSession.flush_failed')))console.log(message);
 }
}
"""
    try:
        fallback = subprocess.run(['docker', 'exec', name, 'node', '-e', script, str(since)],
                                  capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return text
    if fallback.returncode != 0:
        return text
    file_text = fallback.stdout
    file_recall = recall_receipt(file_text, allow_recall_failure)
    receipt_fields = ('hits', 'context_chars', 'injected', 'truncated', 'soft_timed_out')
    console_complete = console_recall is not None and 'hits' in console_recall
    file_complete = file_recall is not None and 'hits' in file_recall
    if console_complete and file_complete and any(console_recall[key] != file_recall[key] for key in receipt_fields):
        raise RuntimeError('Conflicting recall receipts across native log sources')
    # Count one complete receipt, but preserve diagnostics from both sources.
    # A failure-only file log must not replace a complete console receipt.
    selected = file_text if file_complete else text
    for marker in ('memos.agent_end.skipped', 'memos.onTurnEnd',
                   'memos.onTurnStart.failed', 'memos.onTurnStart.soft_timeout',
                   'memos.onTurnStart.late_failure'):
        if marker not in selected and (marker in text or marker in file_text):
            selected += '\n' + marker
    return selected


def load_runtime():
    root = Path(os.environ['MEMOS_LOCAL_RUNTIME_DIR']).resolve()
    info = json.loads((root / 'runtime.json').read_text())
    if info.get('trace_user_text'):
        raise ValueError('Deploy a fresh runtime with the unmodified official MemOS plugin')
    if info.get('version') != VERSION or info.get('ingest_recall') != 'native_enabled':
        raise ValueError('Requires pinned 2.0.8 and explicit ingest_recall=native_enabled acknowledgment')
    # Deployment binds actual ports/ID at run time without rewriting immutable provenance.
    if os.environ.get('MEMOS_LOCAL_GATEWAY_CONTAINER'):
        info = {**info, 'container': os.environ['MEMOS_LOCAL_GATEWAY_CONTAINER'],
                'gateway_url': os.environ['OPENCLAW_GATEWAY_URL'],
                'viewer_url': os.environ['MEMOS_LOCAL_VIEWER_URL']}
    upstream = Path(info['plugin_path'])
    package = json.loads((upstream / 'package.json').read_text())
    if package.get('name') != '@memtensor/memos-local-plugin' or package.get('version') != VERSION:
        raise ValueError('Official package version mismatch')
    for relative, expected in info['plugin_hashes'].items():
        if digest(upstream / relative) != expected:
            raise ValueError('Official plugin changed: ' + relative)
    if digest(root / 'memos/config.yaml') != info['memos_config_sha256']:
        raise ValueError('MemOS model/algorithm configuration changed')
    gateway = json.loads((root / 'openclaw.json').read_text())
    entry = gateway['plugins']['entries'][PLUGIN]
    if gateway['plugins']['slots']['memory'] != PLUGIN or entry.get('enabled') is not True:
        raise ValueError('MemOS must own the memory slot')
    if entry.get('hooks', {}).get('allowConversationAccess') is not True:
        raise ValueError('Native agent_end requires hooks.allowConversationAccess=true')
    if os.environ.get('OPENCLAW_TRANSPORT') != 'http':
        raise ValueError('HTTP transport required')
    if os.environ.get('OPENCLAW_GATEWAY_TOKEN') != gateway['gateway']['auth']['token']:
        raise ValueError('Dedicated Gateway token mismatch')
    if os.environ.get('OPENCLAW_GATEWAY_URL', '').rstrip('/') != info['gateway_url']:
        raise ValueError('Dedicated Gateway URL mismatch')
    if Path(os.environ.get('OPENCLAW_STATE_DIR', '')).resolve() != root / 'state':
        raise ValueError('Dedicated state path mismatch')
    inspection = json.loads(subprocess.check_output(['docker', 'inspect', info['container']], text=True, timeout=15))[0]
    if (inspection['Config'].get('Labels') or {}).get('memory-bench.runtime') != str(root):
        raise ValueError('Container does not belong to dedicated runtime')
    env = dict(v.split('=', 1) for v in inspection['Config']['Env'] if '=' in v)
    if env.get('MEMOS_HOME') != '/runtime/memos' or env.get('OPENCLAW_STATE_DIR') != '/runtime/state':
        raise ValueError('Container memory/state directories are not isolated')
    mounts = inspection.get('Mounts', [])
    if not any(Path(m['Source']).resolve() == root and m['Destination'] == '/runtime' for m in mounts):
        raise ValueError('Missing dedicated runtime mount')
    if not any(Path(m['Source']).resolve() == upstream and m['Destination'] == '/official' and not m['RW'] for m in mounts):
        raise ValueError('Official package must be mounted read-only')
    return root, info, gateway


def audit_tools(records):
    calls = {}
    for row in records:
        message = row.get('message', {})
        if message.get('role') == 'assistant':
            for call in message.get('content', []):
                if not isinstance(call, dict) or call.get('type') != 'toolCall':
                    continue
                if call['id'] in calls:
                    raise ValueError('Duplicate toolCallId')
                calls[call['id']] = {'name': call['name'], 'completed': False}
        elif message.get('role') == 'toolResult':
            item = calls.get(message.get('toolCallId'))
            if item is None or item['completed']:
                raise ValueError('Unmatched or repeated tool result')
            if message.get('toolName') != item['name']:
                raise ValueError('Tool result name mismatch')
            item.update(completed=True, succeeded=not message.get('isError', False))
    counts = {}
    unauthorized = 0
    for call in calls.values():
        name = call['name']
        counts[name] = counts.get(name, 0) + 1
        if call.get('succeeded') and name not in QA_READ_ONLY_TOOLS:
            unauthorized += 1
    incomplete = sum(not call['completed'] for call in calls.values())
    return {'tool_calls': counts, 'unauthorized_successful_tools': unauthorized,
            'incomplete_tools': incomplete, 'qa_valid': not unauthorized and not incomplete}


def audit_session(root, pending, handle):
    sid = handle['session_id']
    if not re.fullmatch(r'[A-Za-z0-9_-]+', sid):
        raise ValueError('Invalid actual session ID')
    directory = root / 'state/agents/main/sessions'
    if openclaw_sessions.lookup(directory, pending['session_key']) != sid:
        raise ValueError('Actual QA session index mismatch')
    path = openclaw_sessions.transcript(directory, sid)
    if not path:
        raise ValueError('Missing QA transcript')
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if not records or not any(x.get('message', {}).get('role') == 'assistant' for x in records):
        raise ValueError('Missing QA transcript')
    result = audit_tools(records)
    result.update(session_key=pending['session_key'], session_id=sid, transcript_sha256=digest(path))
    return result


def captured_trace_id(db_path, capture, key):
    details = capture['output'].get('details', [])
    if len(details) != 1 or details[0].get('action') != 'stored':
        raise RuntimeError('Expected exactly one stored native trace')
    trace_id = details[0].get('traceId')
    if not isinstance(trace_id, str) or not trace_id:
        raise RuntimeError('Native capture missing traceId')
    with sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True) as db:
        row = db.execute('SELECT session_id FROM traces WHERE id=?', (trace_id,)).fetchone()
    if not row or row[0] != 'openclaw::main::' + key:
        raise RuntimeError('Captured trace does not belong to ingest session')
    return trace_id


def set_phase_config(config, capture, *, finished=False):
    config['plugins']['allow'] = [PLUGIN]
    config['plugins']['load']['paths'] = ['/official']
    entry = config['plugins']['entries'][PLUGIN]
    entry['config'] = {
        'memory_add': {'enabled': capture},
        'memory_search': {'enabled': not capture},
    }
    config['plugins']['entries'] = {PLUGIN: entry}
    config['tools'] = ({'deny': ['*']} if capture or finished else
                       {'allow': list(QA_READ_ONLY_TOOLS)})


def configure(root, info, config, capture, *, finished=False):
    set_phase_config(config, capture, finished=finished)
    save(root / 'openclaw.json', config)
    subprocess.run(['docker', 'restart', '--time', '120', info['container']], check=True, capture_output=True, timeout=150)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(info['gateway_url'] + '/readyz', timeout=2) as r:
                if r.status == 200:
                    # Read the original plugin's own health, not just Gateway health.
                    with urllib.request.urlopen(info['viewer_url'] + '/api/v1/health', timeout=3) as h:
                        health = json.load(h)
                    if health.get('ok') and health.get('service') == PLUGIN:
                        return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise TimeoutError('Dedicated Gateway / official MemOS plugin not ready')


def reset_sample(root, info, config):
    # Stop the Gateway and its plugin daemon before touching their files.
    memory_config = (root / 'memos/config.yaml').read_bytes()
    subprocess.run(['docker', 'stop', '--time', '120', info['container']],
                   check=True, capture_output=True, timeout=150)
    keep = {'runtime.json', 'phase.json', 'openclaw.json', 'lifecycle.lock'}
    upstream = Path(info['plugin_path'])
    if upstream.parent == root:
        keep.add(upstream.name)
    for path in root.iterdir():
        if path.name in keep:
            continue
        if path.is_symlink() or not path.is_dir():
            path.unlink()
        else:
            shutil.rmtree(path)
    memory = root / 'memos'
    memory.mkdir(mode=0o700)
    with os.fdopen(os.open(memory / 'config.yaml', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as output:
        output.write(memory_config)
    (root / 'state').mkdir(mode=0o700)
    config['agents']['defaults']['workspace'] = '/runtime/workspace'
    # Managed deployments start with an implicit main agent.
    config['agents'].pop('list', None)


def session_key(request):
    meta = request.get('metadata', {})
    agent = str(meta.get('agent_id') or os.environ.get('OPENCLAW_AGENT_ID') or 'main').lower()
    if agent != 'main':
        raise ValueError('Only main Agent supported in this exclusive runtime')
    key = str(meta.get('session_key') or '').lower()
    if not key and meta.get('session_id'):
        key = 'agent:main:explicit:' + str(meta['session_id']).lower()
    if not key:
        raise ValueError('Explicit fresh session required')
    if not key.startswith('agent:'):
        key = 'agent:main:' + key
    if not key.startswith('agent:main:'):
        raise ValueError('Session belongs to another Agent')
    return key


def qa_lease_key(request):
    inputs = request.get('inputs', {})
    agent = inputs.get('agent_request', {})
    if (request.get('runtime_context', {}).get('concurrent_plugin_qa')
            and agent.get('metadata', {}).get('purpose') == 'memory_qa'):
        return 'qa_pending:' + agent['task_id']
    return 'pending'


def _dispatch(request, root, info, config):
    state_path = root / 'phase.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    action, inputs = request['action'], request.get('inputs', {})
    owner = request.get('runtime_context', {}).get('run_dir')
    if not owner:
        raise ValueError('runtime_context.run_dir required')
    pool_root = os.environ.get('MEMORY_BENCH_POOL_RUN_DIR')
    sample_parent = Path(pool_root) / 'artifacts/sample-runtimes' if pool_root else None
    reuse = (sample_parent is not None and state.get('phase') == 'finished'
             and action in ('validate', 'prepare') and state.get('owner') != owner
             and Path(state['owner']).resolve().parent == sample_parent
             and Path(owner).resolve().parent == sample_parent)
    if state.get('owner') and state['owner'] != owner and not reuse:
        raise ValueError('Runtime already belongs to another run; use a fresh directory')
    lease = qa_lease_key(request)
    db = root / 'memos/data/memos.db'
    output = {}
    if action == 'validate':
        output = {'implementation': 'official_memos_local', 'version': VERSION, 'ingest_recall': 'native_enabled', 'memory_algorithm': 'native_lightweight', 'detail_tool': DETAIL_DISCLOSURE}
    elif action == 'prepare':
        scope = inputs.get('scope_id')
        if not scope:
            raise ValueError('scope_id required')
        previous_scope = state.get('scope_id')
        completed_scopes = state.get('completed_scopes', [])
        if state.get('owner'):
            if (not info.get('serial_samples') or (state.get('phase') != 'qa' and not reuse)
                    or scope == previous_scope or scope in completed_scopes):
                raise ValueError('Cannot repeat prepare for the active or a completed sample')
            if state.get('pending') or any(key.startswith('qa_pending:') for key in state):
                raise ValueError('Unfinished request prevents switching samples')
            reset_sample(root, info, config)
            completed_scopes = [*completed_scopes, previous_scope]
        if any(db_snapshot(db)['counts'].values()):
            raise ValueError('Runtime memory is not empty')
        state = {'owner': owner, 'scope_id': scope, 'phase': 'ingest', 'pending': None, 'trace_ids': []}
        if completed_scopes:
            state['completed_scopes'] = completed_scopes
        save(Path(owner) / 'artifacts/memory_plugin/openclaw-memos-local/detail-tool-policy.json', DETAIL_DISCLOSURE)
        configure(root, info, config, True)
        output = {'scope_id': scope, 'ingest_recall': 'native_enabled', 'previous_scope': previous_scope}
    elif action == 'finalize':
        if state.get('owner') != owner:
            raise ValueError('Cannot finalize another runtime')
        configure(root, info, config, False, finished=True)
        state['phase'] = 'finished'
        output = {'capture_disabled': True, 'pending_failure_preserved': bool(state.get('pending'))}
    else:
        if not state.get('owner') or state.get('phase') == 'finished':
            raise ValueError('Active prepared runtime required')
        if action == 'set_phase':
            phase = inputs.get('phase')
            if phase not in ('ingest', 'qa'):
                raise ValueError('Invalid phase')
            if state.get('pending') or any(k.startswith('qa_pending:') for k in state):
                raise ValueError('Unfinished request prevents phase change')
            if phase != state['phase']:
                if phase == 'ingest':
                    raise ValueError('Cannot return from QA to ingest')
                if db_snapshot(db)['retry_count']:
                    raise ValueError('Unfinished embedding retries prevent QA')
                configure(root, info, config, False)
                state['phase'] = phase
            output = {'phase': phase, 'capture': phase == 'ingest', 'recall': True}
            if inputs.get('recover_read_only') and phase == 'qa':
                output['read_only_verified'] = True
        elif action == 'before_agent':
            if state.get("pending") or state.get(lease):
                raise ValueError('Previous request incomplete; parallel/replayed calls are not allowed')
            req = inputs['agent_request']; meta = req.get('metadata', {})
            phase = 'ingest' if meta.get('purpose') == 'memory_ingest' else 'qa'
            if phase != state['phase'] or meta.get('scope_id') != state['scope_id']:
                raise ValueError('Scope/phase mismatch')
            key = session_key(req)
            index = root / 'state/agents/main/sessions'
            if key in state.get('failed_ingest_sessions', []) or key in state.get('failed_qa_sessions', []) or openclaw_sessions.lookup(index, key) is not None:
                raise ValueError('Session already exists')
            state[lease] = {'nonce': uuid.uuid4().hex, 'session_key': key, 'phase': phase, 'log_since': time.time(), 'before': db_snapshot(db)}
            output = state[lease]
        elif action == 'after_agent':
            pending = state.get(lease)
            if not pending or inputs.get('check_context') != pending:
                raise ValueError('Receipt context mismatch')
            result = inputs['agent_result']; handle = result.get('output', {}).get('session_handle', {})
            if result.get('status') != 'ok' or handle.get('gateway_session_key') != pending['session_key'] or not handle.get('session_id'):
                raise ValueError('Agent failed or actual session does not match')
            deadline = time.monotonic() + info.get('completion_timeout_seconds', 600)
            scoped_capture = pending["phase"] == "ingest" and bool(state.get("failed_ingest_sessions"))
            while time.monotonic() < deadline:
                log_args = {'allow_recall_failure': True} if pending['phase'] == 'ingest' else {}
                log = container_logs(info['container'], pending['log_since'], **log_args) if lease == 'pending' and not scoped_capture else ''
                recall = (recall_receipt(log, **log_args) if lease == 'pending' and not scoped_capture else
                          {'recall_verified': False, 'recall_verification_reason': 'gateway_window_shared'})
                snapshot = db_snapshot(db)
                capture = capture_receipt(db, pending['before']['add_id'], pending['session_key']) if pending['phase'] == 'ingest' else None
                if pending['phase'] == 'qa':
                    if snapshot['counts'] != pending['before']['counts'] or snapshot['add_id'] != pending['before']['add_id']:
                        raise RuntimeError('Memory write occurred during QA')
                    done = lease != 'pending' or (recall and 'memos.agent_end.skipped' in log)
                else:
                    done = capture and snapshot['retry_count'] == 0 and (scoped_capture or (recall and 'memos.onTurnEnd' in log))
                if done:
                    break
                time.sleep(0.5)
            else:
                raise TimeoutError('Native MemOS completion receipt missing; original answer retained')
            if pending['phase'] == 'ingest':
                trace_id = captured_trace_id(db, capture, pending['session_key'])
                if trace_id in state['trace_ids']:
                    raise RuntimeError('Duplicate ingest trace')
                state['trace_ids'].append(trace_id)
            audit = None
            if pending['phase'] == 'qa':
                try:
                    audit = audit_session(root, pending, handle)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    audit = {'qa_valid': False, 'error_type': type(exc).__name__, 'reason': 'tool_audit_unverifiable'}
            proof = {**pending, 'actual_session_id': handle['session_id'], 'recall': recall, 'capture': capture, 'after': snapshot, 'verification': ('session_bound_sqlite_capture' if scoped_capture else 'session_tool_audit_and_sqlite_snapshot' if lease != 'pending' else 'exclusive_serial_gateway_and_native_sqlite_receipt'), 'version': VERSION, 'detail_tool': DETAIL_DISCLOSURE, 'tool_audit': audit}
            receipt = Path(owner) / 'artifacts/memory_plugin/openclaw-memos-local' / (pending['nonce'] + '.json')
            save(receipt, proof)
            if lease == 'pending':
                state['pending'] = None
            else:
                state.pop(lease, None)
            output = {'checked': True, 'phase': pending['phase'], 'receipt': str(receipt), 'recall': recall}
            if audit is not None:
                if audit.get('unauthorized_successful_tools'):
                    output.update(qa_valid=False, qa_memory_status='violation',
                                  recall_verification_reason='unauthorized_qa_tool')
                elif not audit['qa_valid']:
                    save(state_path, state)
                    return {'protocol_version': 'memory-plugin/1', 'status': 'failed', 'state': 'failed',
                            'output': {**output, 'qa_valid': False}, 'artifacts': [], 'metrics': [],
                            'error': {'type': 'InvalidQAToolAudit', 'message': 'QA invalid: tool audit failed; see ' + str(receipt)}}
                else:
                    output['recall_verified'] = bool(recall and recall.get('recall_verified', True))
                    if not output['recall_verified']:
                        output['recall_verification_reason'] = (recall or {}).get('recall_verification_reason') or 'native_recall_receipt_missing'
        else:
            raise ValueError('Unsupported lifecycle action: ' + action)
    save(state_path, state)
    return {'protocol_version': 'memory-plugin/1', 'status': 'ok', 'state': 'completed', 'operation': {}, 'output': output, 'artifacts': [], 'metrics': [], 'error': {}}


def dispatch(request, root, info, config):
    try:
        return _dispatch(request, root, info, config)
    except Exception as exc:
        # Only the matching callback can recover its own lease.
        state_path = root / 'phase.json'
        if request.get('action') != 'after_agent' or not state_path.exists():
            raise
        state = json.loads(state_path.read_text())
        lease = qa_lease_key(request)
        pending = state.get(lease)
        inputs = request.get('inputs', {})
        owner = request.get('runtime_context', {}).get('run_dir')
        if (not pending or state.get('owner') != owner
                or state.get('phase') != pending.get('phase') or pending.get('phase') not in ('qa', 'ingest') or inputs.get('check_context') != pending):
            raise
        result = inputs.get('agent_result', {})
        handle = result.get('output', {}).get('session_handle', {})
        if (result.get('status') not in ('ok', 'failed')
                or handle.get('gateway_session_key') not in (None, pending['session_key'])
                or (result.get('status') == 'ok' and
                    (handle.get('gateway_session_key') != pending['session_key'] or not handle.get('session_id')))):
            raise
        if pending['phase'] == 'ingest':
            receipt = Path(owner) / 'artifacts/memory_plugin/openclaw-memos-local' / (pending['nonce'] + '-failure.json')
            save(receipt, {**pending, 'error_type': type(exc).__name__, 'ingest_verified': False})
            state.setdefault('failed_ingest_sessions', []).append(pending['session_key'])
            state['pending'] = None
            save(state_path, state)
            raise
        proof = {**pending, 'error_type': type(exc).__name__, 'qa_valid': False,
                 'recovery': 'blocked'}
        receipt = Path(owner) / 'artifacts/memory_plugin/openclaw-memos-local' / (pending['nonce'] + '-failure.json')
        save(receipt, proof)
        try:
            db = root / 'memos/data/memos.db'
            before = pending['before']
            if db_snapshot(db) != before:
                raise RuntimeError('Memory changed during failed QA')
            # Restart the dedicated read-only Gateway to end all late hooks.
            # configure waits for both Gateway and native plugin readiness.
            if lease == 'pending':
                configure(root, info, config, False)
            after = db_snapshot(db)
            if after != before:
                raise RuntimeError('Memory changed during QA recovery')
            proof.update(recovery='gateway_restarted_read_only' if lease == 'pending' else 'session_closed', after=after)
            save(receipt, proof)
            state.setdefault('failed_qa_sessions', []).append(pending['session_key'])
            if lease == 'pending':
                state['pending'] = None
            else:
                state.pop(lease, None)
            save(state_path, state)
        except Exception as recovery_error:
            proof.update(recovery='blocked', recovery_error_type=type(recovery_error).__name__)
            save(receipt, proof)
        # Recovery never converts this answer to success or retries the QA.
        raise


def run(request):
    root, info, config = load_runtime()
    with open(root / 'lifecycle.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return dispatch(request, root, info, config)


if __name__ == '__main__':
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        result = {'protocol_version': 'memory-plugin/1', 'status': 'failed', 'state': 'failed', 'output': {}, 'error': {'type': type(exc).__name__, 'message': str(exc)}, 'artifacts': [], 'metrics': []}
    json.dump(result, sys.stdout)
