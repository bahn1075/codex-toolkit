from _paths import ROOT
import contextlib
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
import mem0_session as session

with tempfile.TemporaryDirectory() as temp:
    home = Path(temp)
    state = home / 'queue'
    state.mkdir()
    sid = '11111111-1111-4111-8111-111111111111'
    original = home / 'sessions' / 'missing.jsonl'
    archived = home / 'archived_sessions' / original.name
    job = state / f'{sid}-0001.job.json'
    pending = state / f'{sid}.pending.json'
    summary = state / f'{sid}.summary.json'
    def reset():
        job.write_text(json.dumps({'session': sid, 'path': str(original), 'end': 1}))
    cursor = state / f'{sid}.cursor.json'
    cursor.write_text('invalid checkpoint')
    pending.write_text('{"facts": ["keep"]}')
    summary.write_text('{"facts": ["keep"]}')
    with patch.object(session, 'HOME', home), patch.object(session, 'STATE', state):
        reset()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            session.drain()
        assert not job.exists()
        assert 'SKIPPED ' in out.getvalue() and 'missing transcript' in out.getvalue()
        assert pending.exists() and summary.exists()
        assert cursor.read_text() == 'invalid checkpoint'
        cursor.unlink()
        archived.parent.mkdir()
        archived.write_text('{}\n')
        reset()
        with patch.object(session, 'transcript_prefix', side_effect=FileNotFoundError('other file')) as probe:
            try:
                session.process_job(job)
            except FileNotFoundError:
                pass
            else:
                raise AssertionError('Unexpected success')
            assert probe.call_args.args[0] == archived
        assert job.exists(), 'other missing files must remain retryable'
        archived.unlink()
        reset()
        original_stat = Path.stat
        def inaccessible(path, *args, **kwargs):
            if path == original:
                raise PermissionError('unavailable')
            return original_stat(path, *args, **kwargs)
        with patch.object(Path, 'stat', inaccessible):
            try:
                session.process_job(job)
            except PermissionError:
                pass
            else:
                raise AssertionError('Permission failure must remain retryable')
        assert job.exists()
print('Missing transcript checks passed')
