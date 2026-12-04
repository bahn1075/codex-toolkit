#!/usr/bin/env python3
"""Queue completed-turn/session work; checkpoint only successfully stored transcript ranges."""
import fcntl
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import uuid


HOME = Path.home() / '.codex'
STATE = HOME / 'toolkit/mem0-sessions'
_active_generation = None
MAX_TEXT = 12000
MIN_CHUNK = 1500
AGY_SURFACES = ('antigravity', 'antigravity-cli', 'antigravity-ide')


class TranscriptChangedError(ValueError):
    pass


class WorkerHandoff(Exception):
    pass


def worker_generation():
    try:
        return json.loads((STATE / 'worker-generation.json').read_text())
    except FileNotFoundError:
        return ''


def check_worker_handoff():
    if _active_generation is not None and worker_generation() != _active_generation:
        raise WorkerHandoff


def write_json(path, value):
    tmp = path.with_name(path.name + f'.{os.getpid()}.tmp')
    with tmp.open('w', encoding='utf-8') as out:
        os.chmod(tmp, 0o600)
        json.dump(value, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(path)


def redact(text):
    text = re.sub(r'-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----',
                  '[REDACTED PRIVATE KEY]', text, flags=re.S)
    text = re.sub(r'\b(?:ctx7sk-|github_pat_|gh[pousr]_|sk-)[A-Za-z0-9_-]{16,}',
                  '[REDACTED TOKEN]', text)
    text = re.sub(r'(?i)("(?:password|passwd|api[_-]?key|access[_-]?token|secret|token)"\s*:\s*)"(?:\\.|[^"\\])*"',
                  r'\1"[REDACTED]"', text)
    return re.sub(r'(?i)\b(password|passwd|api[_-]?key|access[_-]?token|secret)\s*[:=]\s*\S+',
                  r'\1=[REDACTED]', text)


def complete_end(path, include_valid_tail=False):
    """Snapshot the byte offset after the last complete JSONL record."""
    size = path.stat().st_size
    end = size
    with path.open('rb') as source:
        while end:
            start = max(0, end - 65536)
            source.seek(start)
            tail = source.read(end - start)
            newline = tail.rfind(b'\n')
            if newline >= 0:
                complete = start + newline + 1
                if include_valid_tail and complete < size:
                    source.seek(complete)
                    try:
                        json.loads(source.read())
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        pass
                    else:
                        return size
                return complete
            end = start
    return 0


def transcript_hash(path, end):
    """Fingerprint a queued byte range without parsing or retaining the transcript."""
    digest = hashlib.sha256()
    with path.open('rb') as source:
        while end:
            chunk = source.read(min(end, 1024 * 1024))
            if not chunk:
                return None
            digest.update(chunk)
            end -= len(chunk)
    return digest.hexdigest()


def parse_hook_event(event):
    if 'hook_event_name' in event:
        return {
            'source': 'codex',
            'hook_event_name': event.get('hook_event_name'),
            'session_id': event.get('session_id'),
            'transcript_path': event.get('transcript_path'),
            'workspace_paths': (),
        }
    if 'hookEventName' in event:
        workspaces = event.get('workspacePaths') or ()
        if not isinstance(workspaces, list):
            workspaces = ()
        return {
            'source': 'antigravity',
            'hook_event_name': event.get('hookEventName'),
            'session_id': event.get('conversationId') or event.get('sessionId'),
            'transcript_path': event.get('transcriptPath'),
            'workspace_paths': tuple(w for w in workspaces if isinstance(w, str) and os.path.isabs(w)),
        }
    raise ValueError('Expected SessionStart, Stop or SessionEnd')


def antigravity_roots(workspace_paths=()):
    gemini_home = HOME.parent / '.gemini'
    roots = [gemini_home / surface for surface in AGY_SURFACES]
    for workspace in workspace_paths:
        ws_gemini = Path(workspace) / '.gemini'
        roots.extend(ws_gemini / surface for surface in AGY_SURFACES)
    return roots


def enqueue(event):
    parsed = parse_hook_event(event)
    hook_name = parsed['hook_event_name']
    if hook_name not in ('SessionStart', 'Stop', 'SessionEnd'):
        raise ValueError('Expected SessionStart, Stop or SessionEnd')
    if hook_name in ('Stop', 'SessionEnd'):
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        session = str(uuid.UUID(parsed['session_id']))
        if parsed['source'] == 'antigravity':
            raw_transcript = parsed['transcript_path']
            roots = antigravity_roots(parsed['workspace_paths'])
            if not raw_transcript:
                candidates = [
                    root / 'brain' / session / '.system_generated/logs/transcript_full.jsonl'
                    for root in roots
                ] + [
                    root / 'brain' / session / '.system_generated/logs/transcript.jsonl'
                    for root in roots
                ]
                found = next((c for c in candidates if c.is_file() and not c.is_symlink()), None)
                raw_transcript = str(found) if found else None
            if raw_transcript:
                candidate = Path(raw_transcript)
                if not candidate.exists():
                    resolved_parent = candidate.parent.resolve()
                    if not any(resolved_parent.is_relative_to(root.resolve()) for root in roots):
                        raise ValueError('Transcript is outside Antigravity session directories')
                else:
                    path = candidate.resolve(strict=True)
                    if not any(path.is_relative_to(root.resolve()) for root in roots):
                        raise ValueError('Transcript is outside Antigravity session directories')
                    if path.name == 'transcript.jsonl':
                        full_path = path.with_name('transcript_full.jsonl')
                        if full_path.is_file() and not full_path.is_symlink() and full_path.stat().st_size > 0:
                            path = full_path.resolve(strict=True)
                    end = complete_end(path)
                    if end:
                        job = STATE / f'{session}-{end:020d}.job.json'
                        if not job.exists():
                            snapshot_hash = transcript_hash(path, end)
                            if snapshot_hash is None:
                                raise ValueError('Transcript changed while enqueueing; retry after the next Stop')
                            write_json(job, {'session': session, 'path': str(path), 'end': end,
                                             'sha256': snapshot_hash, 'format': 'antigravity'})
        else:
            if not parsed['transcript_path']:
                raise ValueError(f'{hook_name} has no transcript_path')
            path = Path(parsed['transcript_path']).resolve(strict=True)
            roots = (HOME / 'sessions', HOME / 'archived_sessions')
            if not any(path.is_relative_to(root.resolve()) for root in roots):
                raise ValueError('Transcript is outside Codex session directories')
            # Only enqueue complete JSONL records; a later Stop/SessionEnd picks up a partial tail.
            end = complete_end(path)
            if not end:
                raise ValueError('Transcript contains no complete records')
            job = STATE / f'{session}-{end:020d}.job.json'
            if not job.exists():
                snapshot_hash = transcript_hash(path, end)
                if snapshot_hash is None:
                    raise ValueError('Transcript changed while enqueueing; retry after the next Stop or SessionEnd')
                write_json(job, {'session': session, 'path': str(path), 'end': end,
                                 'sha256': snapshot_hash})
    if not any(STATE.glob('*.job.json')):
        return
    # No Mem0 imports or network I/O in the three-second hook window.
    spawn_worker('--drain')


def spawn_worker(*args):
    with (STATE / 'worker.log').open('ab') as log:
        os.chmod(STATE / 'worker.log', 0o600)
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *args],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True)


def item_text(item):
    return '\n'.join(part['text'] for part in item.get('content', [])
                     if part.get('type') in ('text', 'Text') and isinstance(part.get('text'), str))


def evidence(text):
    """Redact structured and JSON-encoded values before escaping them for extraction."""
    def clean(value):
        if isinstance(value, dict):
            return {key: '[REDACTED]' if re.fullmatch(
                r'password|passwd|api[_-]?key|access[_-]?token|secret|token', str(key), re.I)
                else clean(part) for key, part in value.items()}
        if isinstance(value, list):
            return [clean(part) for part in value]
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except (ValueError, TypeError):
                return redact(value)
            if isinstance(decoded, (dict, list, str)):
                return json.dumps(clean(decoded), ensure_ascii=False, sort_keys=True)
            return redact(value)
        return value
    value = clean(text)
    return redact(value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str))


def task_message(record):
    payload = record.get('payload', {})
    kind = payload.get('type')
    if record.get('type') == 'response_item':
        if kind in ('function_call', 'custom_tool_call'):
            return {'role': 'tool', 'call_id': payload.get('call_id'), 'tool_phase': 'call',
                    'name': payload.get('name'), 'content': evidence({
                        'name': payload.get('name'), 'arguments': payload.get('arguments'),
                        'input': payload.get('input'), 'status': payload.get('status')})}
        if kind in ('function_call_output', 'custom_tool_call_output'):
            return {'role': 'tool', 'call_id': payload.get('call_id'), 'tool_phase': 'result',
                    'content': evidence(payload.get('output', ''))}
        return None  # User/agent messages are mirrored in event_msg; reasoning is not evidence.
    if record.get('type') != 'event_msg':
        return None
    if kind == 'mcp_tool_call_end':
        return {'role': 'tool', 'call_id': payload.get('call_id'), 'tool_phase': 'result',
                'content': evidence({'invocation': payload.get('invocation'),
                                     'result': payload.get('result'), 'error': payload.get('error')})}
    if kind == 'item_completed':
        item = payload.get('item', {})
        kind = item.get('type')
        if kind == 'UserMessage':
            return {'role': 'user', 'content': redact(item_text(item))}
        if kind == 'AgentMessage' and item.get('phase') in ('commentary', 'final', 'final_answer'):
            return {'role': 'final' if item.get('phase') in ('final', 'final_answer') else 'assistant',
                    'content': redact(item_text(item))}
        if kind == 'CommandExecution':
            command = item.get('command') or ''
            if isinstance(command, list):
                command = shlex.join(command)
            return {'role': 'tool', 'call_id': item.get('id'), 'tool_phase': 'result',
                    'content': evidence({'command': command, 'exit_code': item.get('exit_code'),
                        'status': item.get('status'),
                        'output': item.get('aggregated_output') or item.get('formatted_output') or ''})}
        if kind == 'McpToolCall':
            return {'role': 'tool', 'call_id': item.get('id'), 'tool_phase': 'result',
                    'content': evidence({'server': item.get('server'), 'tool': item.get('tool'),
                        'arguments': item.get('arguments'), 'status': item.get('status'),
                        'result': item.get('result'), 'error': item.get('error')})}
        if kind == 'FileChange':
            return {'role': 'tool', 'call_id': item.get('id'), 'tool_phase': 'result',
                    'content': evidence({'changes': item.get('changes'), 'status': item.get('status'),
                        'stdout': item.get('stdout'), 'stderr': item.get('stderr')})}
        return None
    if kind == 'user_message':
        return {'role': 'user', 'content': redact(payload.get('message', ''))}
    if kind == 'agent_message' and payload.get('phase') in ('commentary', 'final', 'final_answer'):
        return {'role': 'final' if payload.get('phase') in ('final', 'final_answer') else 'assistant',
                'content': redact(payload.get('message', ''))}
    return None


def clean_agy_user_content(text):
    if not isinstance(text, str):
        return ''
    match = re.search(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', text, flags=re.S)
    if match:
        return match.group(1)
    text = re.sub(
        r'\n*<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>\s*',
        '\n', text, flags=re.S)
    return text.strip()


def clean_agy_tool_content(text):
    if not isinstance(text, str):
        return text
    text = re.sub(r'\n*The following is a <SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>\s*', '', text, flags=re.S)
    text = re.sub(r'<SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>\s*', '', text, flags=re.S)
    return text.strip()


def agy_record_messages(record):
    if not isinstance(record, dict):
        return []
    step_idx = record.get('step_index')
    rec_type = record.get('type')
    source = record.get('source')
    if rec_type == 'USER_INPUT' or source == 'USER_EXPLICIT':
        content = clean_agy_user_content(record.get('content', ''))
        return [{'role': 'user', 'content': redact(content)}] if content else []
    if rec_type == 'PLANNER_RESPONSE':
        out = []
        tool_calls = record.get('tool_calls') or []
        content = record.get('content')
        if isinstance(content, str) and content.strip():
            out.append({'role': 'assistant' if tool_calls else 'final', 'content': redact(content)})
        for index, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            call_id = call.get('id') or f'agy-step-{step_idx}-call-{index}'
            out.append({
                'role': 'tool',
                'call_id': call_id,
                'tool_phase': 'call',
                'name': call.get('name'),
                'content': evidence({
                    'name': call.get('name'),
                    'arguments': call.get('args') if 'args' in call else call.get('arguments'),
                }),
            })
        return out
    if rec_type in ('GENERIC', 'TOOL_RESPONSE', 'COMMAND_OUTPUT', 'MCP_TOOL_RESULT'):
        raw_content = record.get('content')
        if raw_content is None:
            raw_content = record.get('output', record.get('result'))
        cleaned = clean_agy_tool_content(raw_content) if isinstance(raw_content, str) else raw_content
        if cleaned:
            call_id = record.get('call_id') or f'agy-step-{step_idx}'
            return [{
                'role': 'tool',
                'call_id': call_id,
                'tool_phase': 'result',
                'content': evidence(cleaned),
            }]
    return []


def record_messages(record, fmt='codex'):
    if fmt == 'antigravity':
        return agy_record_messages(record)
    msg = task_message(record)
    return [msg] if msg else []


def message_chunks(messages, limit, skip=0):
    """Yield source slices bounded by serialized size, retaining event identity."""
    current, size = [], 2  # JSON array brackets.
    for message in messages:
        content = message['content']
        if skip >= len(content):
            skip -= len(content)
            continue
        content, skip = content[skip:], 0
        while content:
            available = limit - size - (2 if current else 0)
            overhead = len(json.dumps({**message, 'content': ''}, ensure_ascii=False))
            low, high = 0, min(len(content), max(0, available - overhead))
            while low < high:
                middle = (low + high + 1) // 2
                part = {**message, 'content': content[:middle]}
                if len(json.dumps(part, ensure_ascii=False)) <= available:
                    low = middle
                else:
                    high = middle - 1
            if not low:
                if current:
                    yield current
                    current, size = [], 2
                    continue
                raise ValueError('Event metadata exceeds extraction input budget; checkpoint retained')
            part = {**message, 'content': content[:low]}
            size += len(json.dumps(part, ensure_ascii=False)) + (2 if current else 0)
            current.append(part)
            content = content[low:]
            if content:
                yield current
                current, size = [], 2
    if current:
        yield current


def extract_task_memories(store, messages, previous=None, progress_path=None):
    """Extract semantic records per bounded source window without a lossy final reduction."""
    from mem0_mcp import ExtractionLimitError, extract_task_records
    def excerpt(text, budget=MIN_CHUNK):
        if len(json.dumps(text, ensure_ascii=False)) <= budget:
            return text
        width = min(len(text) // 2, budget // 2)
        while width:
            part = text[:width] + '\n[…context excerpt…]\n' + text[-width:]
            if len(json.dumps(part, ensure_ascii=False)) <= budget:
                return part
            width //= 2
        return '[context omitted]'

    previous_problem = (previous.get('request') or previous['text'].splitlines()[0]) if previous else None
    if previous_problem:
        previous_problem = excerpt(previous_problem)
    source_hash = hashlib.sha256(json.dumps(
        [messages, previous_problem, 3], ensure_ascii=False).encode()).hexdigest()
    progress = {'version': 3, 'source_hash': source_hash, 'consumed': 0,
                'chunk_size': MAX_TEXT, 'facts': []}
    if progress_path is not None and progress_path.exists():
        saved = json.loads(progress_path.read_text())
        # Old summaries cannot supply missing detail; re-read their uncommitted source.
        if saved.get('version') == 3:
            if saved['source_hash'] != source_hash:
                raise ValueError('Extraction source changed; checkpoint retained')
            progress = saved
        elif saved.get('version') == 2:
            # Canonical tool JSON changes character offsets: preserve the cache and replay its source.
            progress_path.replace(progress_path.with_name(
                progress_path.name + f'.{uuid.uuid4().hex}.v2-backup'))
    total = sum(len(message['content']) for message in messages)
    if len(json.dumps({'previous_task': previous_problem, 'events': messages},
                      ensure_ascii=False)) <= MAX_TEXT and progress['consumed'] == 0:
        try:
            return extract_task_records(store, messages, previous_problem)
        except ExtractionLimitError:
            progress['chunk_size'] = MAX_TEXT // 2
    context = {
        'request': next((message['content'] for message in messages if message['role'] == 'user'), ''),
        'latest_result': next((message['content'] for message in reversed(messages)
                               if message['role'] == 'final'), ''),
    }
    seen = {fact['text'] for fact in progress['facts']}
    while progress['consumed'] < total:
        check_worker_handoff()
        budget = MIN_CHUNK
        while True:
            preceding = progress.get('preceding')
            reference = {'role': 'context', 'content': json.dumps({
                **{key: excerpt(text, budget) for key, text in context.items()},
                'preceding_evidence': [{'role': preceding['role'],
                                       'content': excerpt(preceding['content'], budget)}]
                if preceding else []}, ensure_ascii=False)}
            if len(json.dumps(reference, ensure_ascii=False)) <= MAX_TEXT // 3:
                break
            budget //= 2
        limit = min(progress['chunk_size'], MAX_TEXT - len(json.dumps(
            {'previous_task': previous_problem, 'events': [reference]}, ensure_ascii=False)))
        chunk = next(message_chunks(messages, limit, progress['consumed']))
        try:
            facts = extract_task_records(store, [reference, *chunk], previous_problem, allow_empty=True)
        except ExtractionLimitError:
            if progress['chunk_size'] <= MIN_CHUNK:
                raise
            progress['chunk_size'] = max(MIN_CHUNK, progress['chunk_size'] // 2)
            continue
        end = progress['consumed'] + sum(len(message['content']) for message in chunk)
        for fact in facts:
            text = redact(fact['text'])
            if text not in seen:
                progress['facts'].append({'text': text, 'source_start': progress['consumed'],
                                          'source_end': end})
                seen.add(text)
        progress['consumed'] = end
        progress['preceding'] = {'role': chunk[-1]['role'], 'content': chunk[-1]['content'][-MIN_CHUNK:]}
        if progress_path is not None:
            write_json(progress_path, progress)
    if not progress['facts']:
        if progress_path is not None:
            progress_path.unlink(missing_ok=True)
        raise ValueError('No task evidence extracted; checkpoint retained')
    return progress['facts']


def transcript_prefix(path, session, checkpoint, fmt='codex'):
    """Relocate rewritten bytes only when the entire stored evidence prefix still matches."""
    offset = checkpoint.get('offset', 0)
    rewritten = bool(offset and transcript_hash(path, offset) != checkpoint['sha256'])
    digest = hashlib.sha256()
    evidence_digest = hashlib.sha256()
    count = 0

    def advance(raw):
        nonlocal count
        digest.update(raw)
        for message in record_messages(json.loads(raw), fmt):
            evidence_digest.update(json.dumps(message, sort_keys=True,
                ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
            count += 1

    with path.open('rb') as transcript:
        meta = json.loads(transcript.readline())
        if fmt == 'antigravity':
            if not isinstance(meta, dict) or ('step_index' not in meta and 'source' not in meta):
                raise ValueError('Transcript session identity mismatch')
            if session not in path.parts and not path.name.startswith(session):
                raise ValueError('Transcript session identity mismatch')
        else:
            if meta.get('type') != 'session_meta' or (
                    meta['payload'].get('session_id') or meta['payload'].get('id')) != session:
                raise ValueError('Transcript session identity mismatch')
        transcript.seek(0)
        if rewritten:
            target = checkpoint.get('evidence_count', 0)
            if not target:
                raise TranscriptChangedError('Transcript prefix changed; checkpoint retained')
            transcript.seek(0)
            digest = hashlib.sha256()
            evidence_digest = hashlib.sha256()
            count = 0
            while count < target:
                raw = transcript.readline()
                if not raw:
                    raise TranscriptChangedError('Transcript was truncated; checkpoint retained')
                advance(raw)
            if count != target or evidence_digest.hexdigest() != checkpoint.get('evidence_sha256'):
                raise TranscriptChangedError('Transcript evidence changed; checkpoint retained')
        else:
            while transcript.tell() < offset:
                raw = transcript.readline()
                if not raw:
                    raise ValueError('Transcript was truncated; checkpoint retained')
                advance(raw)
        cursor = {**checkpoint, 'offset': transcript.tell(), 'sha256': digest.hexdigest(),
                  'evidence_count': count, 'evidence_sha256': evidence_digest.hexdigest()}
    return cursor, digest, evidence_digest, rewritten


def batches(path, session, checkpoint, end, include_valid_tail=False, fmt='codex'):
    """Yield each user request with its observed work once a new request or final arrives."""
    checkpoint, digest, evidence_digest, rewritten = transcript_prefix(path, session, checkpoint, fmt=fmt)
    offset = checkpoint['offset']
    count = checkpoint['evidence_count']
    if rewritten:
        end = complete_end(path, include_valid_tail)
    with path.open('rb') as transcript:
        transcript.seek(offset)
        messages = []
        seen_tools = set()
        start_offset = offset
        while transcript.tell() < end:
            before = {'offset': transcript.tell(), 'sha256': digest.hexdigest(),
                      'evidence_count': count, 'evidence_sha256': evidence_digest.hexdigest()}
            raw = transcript.readline()
            if not raw or transcript.tell() > end or (
                    not raw.endswith(b'\n') and not (include_valid_tail and transcript.tell() == end)):
                raise ValueError('Incomplete transcript record; retry after the next Stop or SessionEnd')
            record = json.loads(raw)
            digest.update(raw)
            extracted = record_messages(record, fmt)
            for message in extracted:
                evidence_digest.update(json.dumps(message, sort_keys=True,
                    ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
                count += 1
            for message in extracted:
                if message and message['content'].strip():
                    if message['role'] == 'user' and messages:
                        if any(part['role'] == 'user' for part in messages):
                            before['start_offset'] = start_offset
                            yield messages, before
                        messages = []
                        seen_tools = set()
                    if not messages:
                        start_offset = before['offset']
                    if message['role'] == 'tool' and message.get('call_id'):
                        identity = (message['call_id'], message['tool_phase'])
                        if identity in seen_tools:
                            continue
                        seen_tools.add(identity)
                    messages.append(message)
                    if message['role'] == 'final':
                        if any(part['role'] == 'user' for part in messages):
                            yield messages, {'offset': transcript.tell(), 'sha256': digest.hexdigest(),
                                             'evidence_count': count,
                                             'evidence_sha256': evidence_digest.hexdigest(),
                                             'start_offset': start_offset}
                        messages = []
                        seen_tools = set()


def process_job(job_path, store_factory=None, user_id='codex', state_dir=None, metadata=None):
    from mem0_mcp import memory
    job = json.loads(job_path.read_text())
    stats = {'messages': 0, 'llm_calls': 0, 'inserted': 0, 'updated': 0}
    session = job['session']
    fmt = job.get('format', 'codex')
    state_dir = Path(state_dir) if state_dir is not None else STATE
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cursor_path = state_dir / f'{session}.cursor.json'
    pending_path = state_dir / f'{session}.pending.json'
    progress_path = state_dir / f'{session}.summary.json'
    path = Path(job['path'])
    try:
        path.stat()
    except FileNotFoundError:
        if fmt == 'antigravity':
            path = path.with_name('transcript.jsonl')
        else:
            path = HOME / 'archived_sessions' / path.name
        try:
            path.stat()
        except FileNotFoundError:
            job_path.unlink()
            return {'skipped': 'missing transcript'}
    cursor = json.loads(cursor_path.read_text()) if cursor_path.exists() else {}
    try:
        cursor, _, _, rewritten = transcript_prefix(path, session, cursor, fmt=fmt)
    except TranscriptChangedError:
        if pending_path.exists():
            raise ValueError('Transcript changed while pending facts exist; checkpoint retained')
        backup = cursor_path.with_name(cursor_path.name + f'.{uuid.uuid4().hex}.replay-backup')
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(cursor_path.read_bytes())
            out.flush()
            os.fsync(out.fileno())
        cursor, _, _, _ = transcript_prefix(path, session, {}, fmt=fmt)
        rewritten = True
        stats['replayed'] = True
    if rewritten or (job.get('sha256') and transcript_hash(path, job['end']) != job['sha256']):
        # Refresh captured jobs first: a crash leaves the old cursor able to retry this repair.
        queued = {queued: json.loads(queued.read_text())
                  for queued in {job_path, *state_dir.glob(f'{session}-*.job.json')}}
        for queued_path, queued_job in queued.items():
            if queued_job.get('session') != session:
                raise ValueError('Queued session identity mismatch')
            queued_job['end'] = complete_end(path, queued_job.get('include_valid_tail', False))
            queued_job['sha256'] = transcript_hash(path, queued_job['end'])
            if queued_job['sha256'] is None:
                raise ValueError('Transcript changed during queue repair; checkpoint retained')
            write_json(queued_path, queued_job)
        job = queued[job_path]
    if cursor_path.exists():
        write_json(cursor_path, cursor)
    if pending_path.exists() and cursor.get('offset'):
        committed = cursor.get('batch_id', f'{session}:{cursor["offset"]}:{cursor["sha256"]}')
        if json.loads(pending_path.read_text())['batch'] == committed:
            pending_path.unlink()
            progress_path.unlink(missing_ok=True)
    if job['end'] <= cursor.get('offset', 0):
        job_path.unlink()
        return stats
    store = None
    for messages, next_cursor in batches(path, session, cursor, job['end'],
                                         job.get('include_valid_tail', False), fmt=fmt):
        check_worker_handoff()
        if messages:
            stats['messages'] += len(messages)
            if store is None:
                store = (store_factory or memory)()
            # Persist extracted facts before inserts so retries never re-extract this batch.
            batch_id = f'{session}:{next_cursor["evidence_count"]}:{next_cursor["evidence_sha256"]}'
            if pending_path.exists():
                pending = json.loads(pending_path.read_text())
                legacy_batch = f'{session}:{next_cursor["offset"]}:{next_cursor["sha256"]}'
                if pending['batch'] not in (batch_id, legacy_batch):
                    raise ValueError('Pending batch mismatch; refusing to skip unsaved facts')
                batch_id = pending['batch']
            else:
                pending = {'batch': batch_id, 'facts': [
                    {**fact, 'text': redact(fact['text'])}
                    for fact in extract_task_memories(store, messages, cursor.get('last_task'),
                                                      progress_path=progress_path)]}
                stats['llm_calls'] += 1
                write_json(pending_path, pending)
            # Once facts are durable, insert retries use pending rather than the summary.
            progress_path.unlink(missing_ok=True)
            last_task = cursor.get('last_task')
            for index, fact in enumerate(pending['facts']):
                check_worker_handoff()
                key = hashlib.sha256(f'{batch_id}:{index}'.encode()).hexdigest()
                filters = {'user_id': user_id, 'toolkit_fact_id': key}
                # Handles a crash after Oracle commit but before local checkpoint commit.
                rows = store.get_all(filters=filters)['results']
                if not rows:
                    result = store.add(fact['text'], user_id=user_id, infer=False,
                                       metadata={**(metadata or {}),
                                                 **({'agent_surface': 'antigravity'} if fmt == 'antigravity' else {}),
                                                 'toolkit_fact_id': key,
                                                 'codex_session_id': session, 'memory_kind': 'task_outcome',
                                                 'codex_batch_id': batch_id,
                                                 'codex_chunk_index': index,
                                                 'codex_chunk_count': len(pending['facts']),
                                                 'codex_transcript_path': str(path),
                                                 'codex_first_offset': next_cursor.get('start_offset', cursor.get('offset', 0)),
                                                 **({'codex_evidence_start': fact['source_start'],
                                                     'codex_evidence_end': fact['source_end']}
                                                    if 'source_start' in fact else {}),
                                                 'codex_last_offset': next_cursor['offset']})
                    rows = store.get_all(filters=filters)['results']
                    if not result.get('results') or not rows:
                        raise RuntimeError('Mem0 insert was not confirmed in Oracle')
                    stats['inserted'] += len(result['results'])
                last_task = {'id': rows[0]['id'], 'key': key, 'text': rows[0]['memory'],
                             'request': next(message['content'] for message in messages
                                             if message['role'] == 'user')}
            next_cursor['batch_id'] = batch_id
            next_cursor['last_task'] = last_task
            write_json(cursor_path, next_cursor)
            pending_path.unlink()
            cursor = next_cursor
        else:
            next_cursor['last_task'] = cursor.get('last_task')
            write_json(cursor_path, next_cursor)
            cursor = next_cursor
    job_path.unlink()
    return stats


def systemd_restart_worker():
    if sys.platform != 'linux' or not shutil.which('systemctl'):
        return False
    systemctl = ['systemctl', '--user']
    unit = 'codex-mem0-retry.service'
    result = subprocess.run([*systemctl, 'show', '-p', 'LoadState', '-p', 'MainPID', unit],
                            capture_output=True, text=True)
    properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if result.returncode or properties.get('LoadState') != 'loaded':
        return False
    if properties.get('MainPID', '0') == '0':
        with (STATE / 'worker.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False  # A hook worker holds the lock. Schedule a handoff instead.
    subprocess.run([*systemctl, 'restart', '--no-block', unit], check=True)
    return True


def resume():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    generation = uuid.uuid4().hex
    write_json(STATE / 'worker-generation.json', generation)
    if systemd_restart_worker():
        print('Mem0 worker restart requested through systemd.')
    else:
        spawn_worker('--drain-after', generation)
        print('Mem0 worker handoff queued.')


def drain(generation=None):
    from mem0_mcp import ExtractionLimitError
    global _active_generation
    # Provider background threads must not retain redirected/closed log streams.
    logging.disable(logging.CRITICAL)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Ordinary timer and hook invocations skip a busy queue. A requested replacement waits.
    with (STATE / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if generation is not None else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        current = worker_generation()
        if generation is not None and current != generation:
            return
        _active_generation = current
        try:
            failed = set()
            for job_path in sorted(STATE.glob('*.job.json')):
                check_worker_handoff()
                session = job_path.name[:36]
                if session in failed:
                    continue
                try:
                    with open(os.devnull, 'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
                        stats = process_job(job_path)
                    if stats.get('skipped') == 'missing transcript':
                        print(f'SKIPPED {job_path.name}: missing transcript', flush=True)
                    else:
                        print(f'OK {job_path.name} {json.dumps(stats)}', flush=True)
                except WorkerHandoff:
                    raise
                except Exception as error:
                    failed.add(session)
                    # Keep provider errors and conversation text out of the persistent log.
                    details = f' {error}' if isinstance(error, ExtractionLimitError) else ''
                    print(f'FAILED {job_path.name}: {type(error).__name__}{details}; pending for retry', flush=True)
        except WorkerHandoff:
            print('Mem0 worker yielded at a checkpoint.', flush=True)
        finally:
            _active_generation = None


if __name__ == '__main__':
    os.umask(0o077)
    if sys.argv[1:] == ['--drain']:
        drain()
    elif sys.argv[1:] == ['--resume']:
        resume()
    elif len(sys.argv) == 3 and sys.argv[1] == '--drain-after':
        drain(sys.argv[2])
    elif not sys.argv[1:]:
        event = json.load(sys.stdin)
        enqueue(event)
        if 'hookEventName' in event:
            if event['hookEventName'] == 'Stop':
                print(json.dumps({'decision': 'allow'}))
            else:
                print('{}')
        elif event.get('hook_event_name') == 'Stop':
            print('{}')
    else:
        raise SystemExit('Usage: mem0_session.py [--drain|--resume]')
