#!/usr/bin/env python3
"""Read-only toolkit, LiteLLM and Mem0 queue status."""
import fcntl
import hashlib
import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

try:
    import tomllib
except ImportError:
    import tomlkit as tomllib


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_json(url, key):
    request = Request(url, headers={'Authorization': 'Bearer ' + key, 'Accept': 'application/json'})
    with build_opener(NoRedirect).open(request, timeout=5) as response:
        return json.load(response)


def model_usage(data, key_hash):
    results = data.get('results')
    if not isinstance(results, list):
        raise ValueError('missing usage results')
    totals = {}
    for day in results:
        breakdown = day['breakdown']
        models, keys = breakdown['models'], breakdown['api_keys']
        if not isinstance(models, dict) or not isinstance(keys, dict):
            raise ValueError('missing key breakdown')
        only_key = bool(keys) and set(keys) == {key_hash}
        for model, entry in models.items():
            by_key = entry.get('api_key_breakdown', {})
            if only_key:
                metrics = entry['metrics']
            elif isinstance(by_key, dict) and key_hash in by_key:
                metrics = by_key[key_hash]['metrics']
            else:
                raise ValueError('cannot verify key attribution')
            fields = ('prompt_tokens', 'completion_tokens', 'total_tokens', 'api_requests')
            if not all(type(metrics.get(field)) is int and metrics[field] >= 0 for field in fields):
                raise ValueError('invalid usage metrics')
            aggregate = totals.setdefault(model, dict.fromkeys(fields, 0))
            for field in fields:
                aggregate[field] += metrics[field]
    return totals


def report(home):
    home = Path(home)
    codex = home / '.codex'
    root = codex / 'toolkit'
    state = root / 'mem0-sessions'
    lines = ['=== 설치 및 설정 상태 ===']
    for name in ('codex', 'agy'):
        found = shutil.which(name)
        lines.append(f'{name}: ' + (f'설치됨 ({found})' if found else '확인 불가 (PATH에 없음)'))
    config_path = codex / 'config.toml'
    try:
        doc = tomllib.loads(config_path.read_text())
        servers = doc.get('mcp_servers', {})
        for name in sorted(set(servers) | {'serena', 'headroom', 'mem0'}):
            entry = servers.get(name)
            if not isinstance(entry, dict):
                status = '설정 없음'
            elif not entry.get('enabled', True):
                status = '비활성'
            elif entry.get('command'):
                cmd = os.path.expanduser(entry['command'])
                status = '설정됨' if (os.access(cmd, os.X_OK) if '/' in cmd else shutil.which(cmd)) else '실행 파일 없음'
            elif entry.get('url'):
                status = 'URL 설정됨'
            else:
                status = '실행 설정 없음'
            lines.append(f'MCP {name}: {status}')
    except (OSError, ValueError, TypeError):
        lines.append('MCP: 설정 파일을 읽거나 해석할 수 없음')
    skills = set()
    for directory in (codex / 'skills', home / '.agents/skills', codex / 'plugins/cache'):
        if directory.is_dir():
            for skill in directory.rglob('SKILL.md'):
                if skill.is_file():
                    skills.add(skill.resolve())
    lines.append(f'Skills: {len(skills)}개 (설치 파일 기준)')
    lines.append('Ponytail: ' + ('설치 파일 있음' if (root / 'repos/ponytail/AGENTS.md').is_file() else '설치 파일 없음'))
    install = root / 'install-state.json'
    try:
        saved = json.loads(install.read_text())
        for key in ('mem0_install', 'headroom_runtime', 'headroom_hardware', 'superpowers_install', 'agy_superpowers_install', 'agy_plugin_configured'):
            if key in saved:
                lines.append(f'{key}: {saved[key]}')
    except (OSError, ValueError, TypeError):
        lines.append('설치 상태 기록: 없음 또는 읽기 실패')

    lines.append('\n=== LiteLLM ===')
    try:
        settings = json.loads((codex / 'mem0.json').read_text())['litellm']
        base, key = settings['base_url'].strip().rstrip('/'), settings['api_key'].strip()
        parsed = urlsplit(base)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or not key:
            raise ValueError('invalid configuration')
        base = urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip('/'), '', ''))
        if not base.endswith('/v1'):
            base += '/v1'
        lines.append(f'API: {base}')
        for label, url in (('모델 목록', base + '/models'), ('사용량', base[:-3] + '/key/info?key=' + hashlib.sha256(key.encode()).hexdigest())):
            try:
                data = request_json(url, key)
                if label == '모델 목록':
                    models = data.get('data')
                    if not isinstance(models, list):
                        raise ValueError('invalid model response')
                    ids = [m['id'] for m in models if isinstance(m, dict) and isinstance(m.get('id'), str)]
                    lines.append(f'모델 목록: 접근 가능 ({len(ids)}개; 실제 추론 상태는 미검증)')
                    lines.extend(f'  모델: {item}' for item in ids)
                else:
                    info = data.get('info')
                    if not isinstance(info, dict):
                        raise ValueError('invalid key response')
                    for field in ('spend', 'max_budget', 'model_spend', 'model_max_budget', 'tpm_limit', 'rpm_limit', 'expires'):
                        if field in info and info[field] is not None:
                            lines.append(f'  {field}: {json.dumps(info[field], ensure_ascii=False)}')
                    lines.append('사용량: 키 정보 조회 완료 (금액은 USD)')
                    budgets = info.get('model_max_budget_usage')
                    if isinstance(budgets, dict) and budgets:
                        for model, budget in budgets.items():
                            if not isinstance(budget, dict):
                                continue
                            used, limit = budget.get('current_spend'), budget.get('budget_limit')
                            if (type(used) in (int, float) and type(limit) in (int, float)
                                    and math.isfinite(used) and math.isfinite(limit)):
                                state_label = '예산 소진' if used >= limit else '예산 잔여'
                                lines.append(f'  {model}: {state_label} (키 예산 USD {used:g}/{limit:g})')
                    else:
                        lines.append('모델별 키 예산 소진 여부: 확인 불가 (예산 사용 정보 없음)')
            except HTTPError as error:
                lines.append(f'{label}: 확인 불가 (HTTP {error.code}, 키 권한 또는 서버 설정 확인)')
            except (OSError, URLError, ValueError, TypeError, AttributeError):
                lines.append(f'{label}: 확인 불가 (연결 또는 응답 오류)')
        day = datetime.datetime.now().astimezone().date().isoformat()
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        url = base[:-3] + '/user/daily/activity?' + urlencode({'start_date': day, 'end_date': day, 'api_key': key_hash})
        try:
            usage = model_usage(request_json(url, key), key_hash)
            lines.append(f'모델별 토큰 사용량: {day} (LiteLLM 일별 기록, 현재 키)')
            if not usage:
                lines.append('  집계된 사용 기록 없음')
            for model, count in sorted(usage.items()):
                lines.append(f"  {model}: 입력={count['prompt_tokens']}, 출력={count['completion_tokens']}, 총={count['total_tokens']}, 요청={count['api_requests']}")
        except HTTPError as error:
            lines.append(f'모델별 토큰 사용량: 확인 불가 (HTTP {error.code}, /user/daily/activity 권한 확인)')
        except (OSError, URLError, ValueError, TypeError, KeyError, AttributeError):
            lines.append('모델별 토큰 사용량: 확인 불가 (연결·응답 또는 키별 집계 확인 실패)')
        lines.append('공급자 한도 소진 여부: 확인 불가 (공급자별 한도 정보 별도 필요)')
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        lines.append('LiteLLM 설정: 없음 또는 유효하지 않음')

    lines.append('\n=== Mem0 worker ===')
    if not state.is_dir():
        lines.append('작업 상태 디렉터리 없음')
    else:
        jobs = list(state.glob('*.job.json'))
        pending = list(state.glob('*.pending.json'))
        lines.append(f'대기 작업: {len(jobs)}개 (처리 중 작업 포함 가능)')
        lines.append(f'미완료 배치: {len(pending)}개 (대기 작업과 중복 가능)')
        lock = state / 'worker.lock'
        try:
            with lock.open('r') as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lines.append('worker: 실행 중')
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                    lines.append('worker: 유휴')
        except OSError:
            lines.append('worker: 확인 불가 (잠금 파일 없음 또는 접근 실패)')
        try:
            with (state / 'worker.log').open('rb') as log:
                log.seek(0, os.SEEK_END)
                log.seek(max(0, log.tell() - 262144))
                entries = log.read().decode('utf-8', errors='replace').splitlines()
            events = [line for line in entries if line.startswith(('OK ', 'FAILED ', 'SKIPPED '))]
            if events:
                latest = events[-1]
                outcome = ('실패 (재시도 대기)' if latest.startswith('FAILED ') else
                           '건너뜀 (원본 없음)' if latest.startswith('SKIPPED ') else '성공')
                lines.append('최근 작업 결과: ' + outcome)
                if latest.startswith('FAILED '):
                    failure = re.search(r': ([A-Za-z_][A-Za-z_0-9]*)(?:[ ;]|$)', latest)
                    if failure:
                        lines.append('최근 오류 유형: ' + failure.group(1))
                success = next((line for line in reversed(events) if line.startswith('OK ')), None)
                if success:
                    match = re.search(r'(\{.*\})$', success)
                    stats = json.loads(match.group(1)) if match else {}
                    lines.append('직전 성공 작업: ' + ', '.join(f'{k}={stats[k]}' for k in ('messages', 'llm_calls', 'inserted', 'updated') if isinstance(stats.get(k), int)))
            else:
                lines.append('최근 작업 결과: 기록 없음')
        except (OSError, ValueError, TypeError):
            lines.append('최근 작업 결과: 로그 없음 또는 읽기 실패')
    output = '\n'.join(lines) + '\n'
    return output.replace(key, '[REDACTED]') if 'key' in locals() and key else output


if __name__ == '__main__':
    try:
        sys.stdout.write(report(Path.home()))
    except BrokenPipeError:
        pass
