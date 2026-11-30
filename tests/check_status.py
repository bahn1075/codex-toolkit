from _paths import ROOT
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

with tempfile.TemporaryDirectory() as temp:
    home = Path(temp)
    codex = home / '.codex'
    state = codex / 'toolkit/mem0-sessions'
    state.mkdir(parents=True)
    (codex / 'skills/example').mkdir(parents=True)
    (codex / 'skills/example/SKILL.md').write_text('skill')
    (codex / 'config.toml').write_text('[mcp_servers.serena]\ncommand = "/bin/sh"\n[mcp_servers.mem0]\nenabled = false\n')
    (codex / 'mem0.json').write_text(json.dumps({'litellm': {'base_url': 'http://localhost:4000/v1', 'api_key': 'secret-test-key'}}))
    (state / 'one.job.json').write_text('{}')
    (state / 'one.pending.json').write_text('{}')
    (state / 'worker.log').write_text('FAILED old.job.json: RuntimeError; pending for retry\nOK one.job.json {"messages": 4, "llm_calls": 1, "inserted": 2, "updated": 0}\n')
    spec = importlib.util.spec_from_file_location('toolkit_status', ROOT / 'lib/status.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def api(url, key):
        assert key == 'secret-test-key'
        if url.endswith('/v1/models'):
            return {'data': [{'id': 'groq/qwen/qwen3.8-27b'}, {'id': '@cf/baai/bge-m3'}]}
        if '/user/daily/activity?' in url:
            assert key not in url and 'api_key=' in url
            return {'results': [{'breakdown': {'api_keys': {hashlib.sha256(key.encode()).hexdigest(): {}}, 'models': {'groq/qwen/qwen3.8-27b': {'metrics': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120, 'api_requests': 2}}}}}]}
        assert '/key/info?key=' in url and key not in url
        return {'info': {'spend': 1.25, 'max_budget': 5, 'model_spend': {'groq/qwen/qwen3.8-27b': 0.5}, 'model_max_budget_usage': {'groq/qwen/qwen3.8-27b': {'current_spend': 1.0, 'budget_limit': 1.0}}, 'token': key}}
    with patch.object(module, 'request_json', side_effect=api):
        out = module.report(home)
    assert 'secret-test-key' not in out
    assert 'serena' in out and 'mem0' in out
    assert 'Skills' in out and '1' in out
    assert '1.25' in out and '0.5' in out
    assert '대기 작업: 1' in out and '미완료 배치: 1' in out
    assert 'messages=4' in out and 'inserted=2' in out
    assert 'groq/qwen/qwen3.8-27b' in out
    assert '입력=100' in out and '출력=20' in out and '총=120' in out
    assert '예산 소진' in out and '공급자 한도' in out
    from urllib.error import HTTPError
    with patch.object(module, 'request_json', side_effect=HTTPError('http://localhost/', 403, 'denied', {}, None)):
        denied = module.report(home)
    assert 'HTTP 403' in denied and 'secret-test-key' not in denied
    (state / 'worker.log').write_text('FAILED one.job.json: FileNotFoundError; pending for retry\n')
    with patch.object(module, 'request_json', side_effect=OSError('secret-test-key')):
        failed = module.report(home)
    assert 'FileNotFoundError' in failed and 'secret-test-key' not in failed
    try:
        module.model_usage({'results': [{'breakdown': {'api_keys': {'other': {}}, 'models': {'model': {'metrics': {}}}}}]}, 'our-key')
    except ValueError:
        pass
    else:
        raise AssertionError('Another key usage must not be attributed to this key')
    mixed = {'results': [{'breakdown': {'api_keys': {'our-key': {}, 'other': {}}, 'models': {
        'model': {'api_key_breakdown': {'our-key': {'metrics': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3, 'api_requests': 1}}}}
    }}}]}
    assert module.model_usage(mixed, 'our-key')['model']['total_tokens'] == 3
    (state / 'worker.log').write_text('SKIPPED one.job.json: missing transcript\n')
    with patch.object(module, 'request_json', side_effect=OSError()):
        skipped = module.report(home)
    assert '원본 없음' in skipped and '건너뜀' in skipped
    (codex / 'mem0.json').unlink()
    for option in ('--status', '--stat'):
        result = subprocess.run(['bash', str(ROOT / 'setup.sh'), option], env={**os.environ, 'HOME': str(home)}, text=True, capture_output=True, timeout=20)
        assert result.returncode == 0, result.stderr
        assert '대기 작업: 1' in result.stdout
print('Status checks passed')
