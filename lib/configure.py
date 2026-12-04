#!/usr/bin/env python3
"""Local config editing and read-only MCP protocol checks. Python 3.11–3.13 + tomlkit."""
import json
import io
import os
import pathlib
import queue
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse
import urllib.request
from getpass import getpass

import tomlkit
from model_api import (select_model, validate_response, inference_connection,
                       inference_request, inference_response, embedding_connection, embedding_request,
                       litellm_connection, litellm_inference_model, LITELLM_EMBEDDING_MODEL)

HOME = pathlib.Path.home()
CODEX = HOME / '.codex'
ROOT = CODEX / 'toolkit'
STATE = ROOT / 'install-state.json'
BUNDLE = pathlib.Path(__file__).resolve().parent
CONFIG = CODEX / 'config.toml'
MEM0_CONFIG = CODEX / 'mem0.json'
AGY_PLUGIN_NAME = 'codex-toolkit'
AGY_RULE_MAX_BYTES = 24000


def agy_plugin_dir(home=None):
    base = pathlib.Path(home) if home is not None else HOME
    return base / '.gemini/config/plugins' / AGY_PLUGIN_NAME


def antigravity_detected(home=None, state=None):
    base = pathlib.Path(home) if home is not None else HOME
    state = state if state is not None else read_state()
    if os.environ.get('CT_AGY') or state.get('agy') or state.get('agy_plugin_configured'):
        return True
    if (base / '.local/bin/agy').exists():
        return True
    gemini = base / '.gemini'
    if any((gemini / name).exists() for name in ('antigravity', 'antigravity-cli', 'antigravity-ide', 'config')):
        return True
    if base == pathlib.Path.home():
        if pathlib.Path('/Applications/Antigravity.app').exists():
            return True
        return bool(shutil.which('agy') or shutil.which('antigravity'))
    return False


def write(path, content, mode=0o600):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f'.tmp-{os.getpid()}')
    tmp.write_text(content, encoding='utf-8')
    tmp.chmod(mode)
    tmp.replace(path)


def read_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def save_state(state):
    write(STATE, json.dumps(state, indent=2) + '\n')


def config():
    return tomlkit.parse(CONFIG.read_text()) if CONFIG.exists() else tomlkit.document()


def save_config(doc):
    text = tomlkit.dumps(doc)
    tomlkit.parse(text)
    write(CONFIG, text)


def table(parent, name):
    if name not in parent:
        parent[name] = tomlkit.table()
    return parent[name]


def safe_path():
    paths = [str(ROOT / 'bin')]
    paths.extend(os.environ['PATH'].split(os.pathsep))
    return os.pathsep.join(dict.fromkeys(p for p in paths if p.startswith('/')))


def replace_block(text, tag, body):
    begin, end = f'<!-- BEGIN {tag} -->', f'<!-- END {tag} -->'
    if text.count(begin) != text.count(end) or text.count(begin) > 1:
        raise RuntimeError(f'Malformed managed block {tag}; refusing overwrite.')
    block = f'{begin}\n{body.rstrip()}\n{end}'
    if begin in text:
        return re.sub(re.escape(begin) + r'.*?' + re.escape(end), lambda _: block, text, flags=re.S)
    return text.rstrip() + '\n\n' + block + '\n'


def launcher(name, args, prefix=''):
    body = '#!/usr/bin/env bash\nset -euo pipefail\n'
    body += 'export PATH=' + shlex.quote(safe_path()) + '\n'
    body += prefix
    body += 'exec ' + shlex.join(args) + ' "$@"\n'
    path = ROOT / 'bin' / name
    write(path, body, 0o700)
    return str(path)


def normalize_computer_use_path(doc):
    """Make ChatGPT Desktop's legacy Computer Use MCP command independent of cwd."""
    servers = doc.get('mcp_servers', {})
    entry = servers.get('computer-use')
    policy = doc.get('shell_environment_policy', {}).get('set', {})
    node_repl_env = servers.get('node_repl', {}).get('env', {})
    root = str(policy.get('SKY_CUA_SERVICE_PATH') or node_repl_env.get('SKY_CUA_SERVICE_PATH') or '')
    command = str(entry.get('command', '')) if entry else ''
    prefix = './Codex Computer Use.app/'
    if os.path.isabs(root) and command.startswith(prefix):
        entry['command'] = str(pathlib.Path(root) / command[len(prefix):])


def write_agy_manifest(plugin_dir):
    logo_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">\n'
        '  <rect x="16" y="16" width="96" height="96" rx="20" fill="#1e293b"/>\n'
        '  <path d="M44 48L60 64L44 80M68 80H86" stroke="#38bdf8" stroke-width="10" '
        'stroke-linecap="round" stroke-linejoin="round" fill="none"/>\n'
        '</svg>\n'
    )
    write(plugin_dir / 'assets/logo.svg', logo_svg, 0o644)
    manifest = {
        'name': AGY_PLUGIN_NAME,
        'displayName': 'Codex Toolkit',
        'version': '1.0.0',
        'description': 'Serena, Headroom, Mem0, and Ponytail integration managed by codex-toolkit.',
        'logo': 'assets/logo.svg',
    }
    write(plugin_dir / 'plugin.json', json.dumps(manifest, indent=2) + '\n', 0o644)


def configure_antigravity(state, specs, doc, policy, pony):
    plugin_dir = agy_plugin_dir(HOME)
    for parent in (HOME / '.gemini', HOME / '.gemini/config', HOME / '.gemini/config/plugins', plugin_dir):
        if parent.is_symlink():
            raise RuntimeError(f'Refusing to write Antigravity plugin through symlink: {parent}')
    write_agy_manifest(plugin_dir)
    agy_servers = {}
    for name, (command, args) in specs.items():
        env = {'PATH': state['path']}
        if name == 'headroom':
            codex_env = doc['mcp_servers']['headroom'].get('env', {})
            env['HEADROOM_MODE'] = 'token'
            env['HEADROOM_SAVINGS_PROFILE'] = 'balanced'
            env['HEADROOM_MCP_READ'] = 'on'
            if 'HEADROOM_MCP_READ_ROOTS' in codex_env:
                env['HEADROOM_MCP_READ_ROOTS'] = str(codex_env['HEADROOM_MCP_READ_ROOTS'])
            env['HEADROOM_KOMPRESS_BACKEND'] = state.get('headroom_hardware', {}).get('backend', 'onnx_cpu')
        agy_servers[name] = {'command': command, 'args': list(args), 'env': env}
    write(plugin_dir / 'mcp_config.json', json.dumps({'mcpServers': agy_servers}, indent=2) + '\n')
    rules_path = plugin_dir / 'rules/AGENTS.md'
    rules_text = rules_path.read_text() if rules_path.exists() else ''
    rules_text = replace_block(rules_text, 'CODEX-TOOLKIT', policy)
    rules_text = replace_block(rules_text, 'PONYTAIL-UPSTREAM', pony)
    write(rules_path, rules_text.lstrip(), 0o644)


def configure():
    state = read_state()
    restore_toolkit_mcp = state.pop('cli_only', False)
    state['path'] = safe_path()
    state['codex'] = os.environ['CT_CODEX']
    if os.environ.get('CT_AGY'):
        state['agy'] = os.environ['CT_AGY']
    state['uv'] = os.environ['CT_UV']
    for key in ('node', 'npm', 'npm_versions', 'graft_binary', 'graft_auto_start'):
        state.pop(key, None)
    agy_active = antigravity_detected(HOME, state)
    if agy_active:
        state['agy_plugin_configured'] = True
    doc = config()
    # Keep login independent from any old OS keychain entry.
    doc['cli_auth_credentials_store'] = 'file'
    features = table(doc, 'features')
    features.pop('codex_hooks', None)
    features['hooks'] = True
    tui = table(doc, 'tui')
    tui['status_line'] = ['model-with-reasoning', 'current-dir', 'thread-name', 'run-state',
                          'five-hour-limit', 'weekly-limit', 'used-tokens',
                          'estimated-thread-cost', 'task-progress']
    tui['status_line_use_colors'] = True
    table(table(doc, 'shell_environment_policy'), 'set')['PATH'] = state['path']
    normalize_computer_use_path(doc)
    servers = table(doc, 'mcp_servers')
    # These were managed by older toolkit releases; no longer retain them in Codex.
    servers.pop('kubernetes', None)
    servers.pop('context7', None)
    servers.pop('graft', None)
    specs = {
        'serena': (str(ROOT / 'bin/serena'), ['start-mcp-server', '--context=codex',
            '--enable-web-dashboard=false', '--open-web-dashboard=false']),
        'headroom': (launcher('headroom-mcp', [str(ROOT / 'uv-tools/headroom-ai/bin/python'),
            str(BUNDLE / 'headroom_setup.py'), 'serve']), []),
        'mem0': (launcher('mem0-mcp', [sys.executable, str(BUNDLE / 'mem0_mcp.py')]), []),
    }
    for name, (command, args) in specs.items():
        entry = table(servers, name)
        # Preserve later user-added limits, disabled_tools and approval settings.
        entry['command'] = command
        entry['args'] = args
        if restore_toolkit_mcp:
            entry['enabled'] = True
        else:
            entry.setdefault('enabled', True)
        entry.setdefault('startup_timeout_sec', 120)
        entry.setdefault('tool_timeout_sec', 180)
        env = table(entry, 'env')
        env['PATH'] = state['path']
        if name == 'headroom':
            env['HEADROOM_MODE'] = 'token'
            env['HEADROOM_SAVINGS_PROFILE'] = 'balanced'
            env['HEADROOM_MCP_READ'] = 'on'
            # Drop the old installer defaults so Headroom uses the session's cwd.
            roots_key = 'HEADROOM_MCP_READ_ROOTS'
            legacy_roots = os.pathsep.join(dict.fromkeys((str(HOME), str(HOME / 'app'), '/app')))
            if env.get(roots_key) == legacy_roots:
                del env[roots_key]
            env['HEADROOM_KOMPRESS_BACKEND'] = state.get('headroom_hardware', {}).get('backend', 'onnx_cpu')
    save_config(doc)
    save_state(state)
    # Older releases used this private prefix only for now-excluded npm tools.
    for path in (ROOT / 'bin/graft-mcp', ROOT / 'bundle/graft_mcp.py', ROOT / 'bundle/check_graft.py'):
        path.unlink(missing_ok=True)
    legacy_npm = ROOT / 'npm'
    if legacy_npm.is_symlink():
        legacy_npm.unlink()
    elif legacy_npm.exists():
        shutil.rmtree(legacy_npm)
    instructions = CODEX / 'AGENTS.md'
    text = instructions.read_text() if instructions.exists() else ''
    policy = (BUNDLE.parent / 'docs/policy.md').read_text()
    text = replace_block(text, 'CODEX-TOOLKIT', policy)
    pony = (ROOT / 'repos/ponytail/AGENTS.md').read_text()
    text = replace_block(text, 'PONYTAIL-UPSTREAM', pony)
    write(instructions, text)
    if agy_active:
        configure_antigravity(state, specs, doc, policy, pony)
    # Aliases only select the same real Codex/Antigravity binaries; no launch-time wrapping needed.
    init = ROOT / 'shell-init.sh'
    prefix_dirs = [os.path.dirname(state['codex'])]
    if state.get('agy'):
        prefix_dirs.append(os.path.dirname(state['agy']))
    prefix_dirs.extend([str(ROOT / 'bin'), os.environ['CT_PREFIX'] + '/bin', os.environ['CT_PREFIX'] + '/sbin'])
    shell_prefix = os.pathsep.join(dict.fromkeys(prefix_dirs))
    init_text = ('# Generated Codex toolkit shell integration\n'
        + 'export PATH=' + shlex.quote(shell_prefix) + ':"$PATH"\n'
        + 'unalias codex 2>/dev/null || true\n'
        + 'alias codex=' + shlex.quote(shlex.quote(state['codex'])) + '\n')
    if state.get('agy'):
        init_text += ('unalias agy 2>/dev/null || true\n'
            + 'alias agy=' + shlex.quote(shlex.quote(state['agy'])) + '\n')
    init_text += ('alias codex-update=' + shlex.quote('bash ' + shlex.quote(str(ROOT / 'bundle/update.sh'))) + '\n'
        + 'alias codex-doctor=' + shlex.quote(shlex.quote(str(ROOT / 'bin/codex-doctor'))) + '\n')
    write(init, init_text)
    zdot = pathlib.Path(os.environ.get('ZDOTDIR') or str(HOME)).expanduser()
    for rc in dict.fromkeys([zdot / '.zshrc', HOME / '.bashrc', HOME / '.bash_profile']):
        current = rc.read_text() if rc.exists() else ''
        line = '[ ! -r ' + shlex.quote(str(init)) + ' ] || . ' + shlex.quote(str(init))
        start, end = '# BEGIN CODEX-TOOLKIT', '# END CODEX-TOOLKIT'
        if start in current and end not in current:
            raise RuntimeError(f'Malformed toolkit block in {rc}')
        updated = re.sub(re.escape(start) + r'.*?' + re.escape(end) + r'\n?', '', current, flags=re.S)
        updated = updated.rstrip() + '\n\n' + start + '\n' + line + '\n' + end + '\n'
        if updated != current:
            if rc.exists():
                backup = rc.with_name(rc.name + '.codex-backup-' + str(time.time_ns()))
                shutil.copy2(rc, backup)
            # Preserve an existing symlink to a dotfiles checkout.
            write(rc.resolve() if rc.is_symlink() else rc, updated,
                  (rc.stat().st_mode & 0o777) if rc.exists() else 0o600)
    launcher('codex-doctor', [sys.executable, str(ROOT / 'bundle/lib/configure.py'), 'doctor'])
    launcher('mem0-import', [sys.executable, str(BUNDLE.parent / 'tools/mem0_import/import_memories.py')])
    launcher('mem0-import-prompt', ['bash', str(BUNDLE.parent / 'tools/mem0_import/import_memories.sh')])


def mem0_api_url(prompt, example, payload, existing=None, response_kind=None):
    """Validate an API URL using a currently loaded local model."""
    print(f'Example: {example}')
    curl = shutil.which('curl')
    if not curl:
        raise RuntimeError('curl is required to validate Mem0 model API URLs.')
    retrying = False
    while True:
        if existing and not retrying:
            print(f'{prompt} existing value: {existing}')
            print('기존값을 그대로 사용하시겠습니까? (엔터 시 기존값 그대로 사용) 아니면 새로운 경로를 입력해주세요: ')
            value = input()
        else:
            value = input(f'{prompt}: ')
        value = value.strip().rstrip('/')
        if not value and existing and not retrying:
            value = existing
        parsed = urlparse(value)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.query or parsed.fragment:
            print(f'{prompt} must be an absolute HTTP(S) URL without query parameters.')
            print('해당 URL은 동작하지 않습니다. 올바른 URL을 다시 입력해주세요.')
            retrying = True
            continue
        if response_kind == 'embedding':
            path_parts = [part for part in parsed.path.rstrip('/').split('/') if part]
            if (not path_parts or path_parts[-1] not in ('embedding', 'embeddings')
                    or (len(path_parts) >= 2 and path_parts[-2] == 'chat')):
                print(f'{prompt} must use an OpenAI-compatible /embedding(s) endpoint.')
                print('해당 URL은 동작하지 않습니다. 올바른 URL을 다시 입력해주세요.')
                retrying = True
                continue
        print('안내: API URL을 검증합니다. (curl로 단순 테스트 수행)')
        print('Test가 진행중입니다')
        try:
            kind = 'embedding' if response_kind == 'embedding' else 'llm'
            _, model = select_model(value, kind)
            request_payload = {**payload, 'model': model}
            if kind == 'llm':
                request_payload['reasoning_effort'] = 'none'
            print(f'현재 서빙 모델: {model}')
            result = subprocess.run([
                curl, '--fail', '--silent', '--show-error', '--max-time', '10',
                '--request', 'POST', value,
                '--header', 'Authorization: Bearer local-no-key',
                '--header', 'Content-Type: application/json',
                '--data', json.dumps(request_payload),
            ], capture_output=True, text=True, timeout=15)
        except (subprocess.TimeoutExpired, OSError, ValueError) as error:
            print(f'{prompt} validation failed: {error}')
            print('해당 URL은 동작하지 않습니다. 올바른 URL을 다시 입력해주세요.')
            retrying = True
            continue
        if result.returncode:
            print(f'{prompt} validation failed: {result.stderr.strip() or "curl request failed"}')
            print('해당 URL은 동작하지 않습니다. 올바른 URL을 다시 입력해주세요.')
            retrying = True
            continue
        try:
            validate_response(json.loads(result.stdout), kind)
        except ValueError as error:
            print(f'{prompt} validation failed: {error}')
            print('해당 URL은 동작하지 않습니다. 올바른 URL을 다시 입력해주세요.')
            retrying = True
            continue
        print('입력하신 경로가 정상작동하였습니다. 해당 값으로 확정합니다')
        return value



def model_choice(prompt, choices, default):
    while True:
        value = input(f'{prompt} ({"/".join(choices)}) [{default}]: ').strip().lower() or default
        if value in choices:
            return value
        print('표시된 항목 중 하나를 입력해주세요.')


def frontier_inference(existing, role):
    """Validate inference with redacted diagnostics and session-local retry defaults."""
    existing = dict(existing)
    defaults = {'gemini': 'https://generativelanguage.googleapis.com/v1beta',
                'anthropic': 'https://api.anthropic.com/v1/messages',
                'openai': 'https://api.openai.com/v1/chat/completions',
                'groq': 'https://api.groq.com/openai/v1/chat/completions',
                'exaone': 'https://api.exaone.ai/v1/chat/completions',
                'cloudflare': ''}
    match = re.search(r'/accounts/([0-9a-fA-F]{32})/', existing.get('api_url') or '')
    account = match.group(1) if match else ''
    while True:
        provider = model_choice(f'Mem0 inference {role} provider', tuple(defaults),
                                existing.get('provider') if existing.get('provider') in defaults else 'gemini')
        previous = existing if existing.get('provider') == provider else {}
        default_url = defaults[provider]
        if provider == 'cloudflare':
            entered_account = input(f'Cloudflare Account ID [{account}]: ').strip() or account
            if not re.fullmatch(r'[0-9a-fA-F]{32}', entered_account):
                print('32자리 Cloudflare Account ID를 입력해주세요.')
                continue
            if entered_account != account:
                previous = {key: value for key, value in previous.items() if key != 'api_url'}
            account = entered_account
            default_url = f'https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1/chat/completions'
        default_model = previous.get('model') or ('k-exaone_v2.5' if provider == 'exaone' else '')
        model = input(f'Model ID [{default_model}]: ').strip() or default_model
        url = input(f'API URL [{previous.get("api_url") or default_url}]: ').strip().rstrip('/')
        url = url or previous.get('api_url') or default_url
        key_hint = '엔터: 직전 입력/기존 키 유지' if previous.get('api_key') else '필수'
        secret = input(f'API key (화면에 표시됩니다; {key_hint}): ').strip() or previous.get('api_key')
        connection = {'provider': provider, 'api_url': url, 'model': model, 'api_key': secret}
        # Keep attempts in memory; the caller saves after validation or HTTP 429.
        existing = connection
        parsed = urlparse(url)
        if (parsed.username is not None or parsed.password is not None
                or (parsed.scheme != 'https' and parsed.hostname not in ('127.0.0.1', 'localhost', '::1'))):
            print('API 키 보호를 위해 HTTPS URL을 입력해주세요. 로컬 테스트 주소만 HTTP를 허용합니다.')
            continue
        try:
            target, headers, body = inference_request(connection, {
                'messages': [{'role': 'user', 'content': 'Return {"ok": true} as JSON.'}],
                'max_tokens': 4096,
                'response_format': {'type': 'json_schema', 'json_schema': {
                    'name': 'connection_test', 'schema': {
                        'type': 'object', 'properties': {'ok': {'type': 'boolean'}},
                        'required': ['ok'], 'additionalProperties': False}}}})
            metadata_only = provider in ('gemini', 'exaone')
            if provider == 'gemini':
                target = target.removesuffix(':generateContent')
            elif provider == 'exaone':
                target = target.removesuffix('/chat/completions') + '/models'
            request = urllib.request.Request(target, headers={**headers, 'User-Agent': 'codex-toolkit/1.0'},
                data=None if metadata_only else json.dumps(body).encode())
            # Reject redirects: never forward a provider API key to another host.
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None
            timeout = 10 if metadata_only else 300
            action = 'API 키·모델 정보 조회' if metadata_only else 'API 응답 생성 검증'
            print(f'{action} 중입니다. 응답을 최대 {timeout}초 기다립니다...', flush=True)
            try:
                with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
                    result = json.load(response)
            except urllib.error.URLError as error:
                if not isinstance(error.reason, ssl.SSLCertVerificationError):
                    raise
                print('Python TLS 검증 실패: 운영체제 인증서를 사용하는 curl로 다시 검증합니다.')
                config_lines = ['header = ' + json.dumps(f'{key}: {value}')
                                for key, value in request.header_items()]
                if not metadata_only:
                    config_lines.append('data = ' + json.dumps(json.dumps(body)))
                curl = subprocess.run([
                    'curl', '--disable', '--silent', '--show-error', '--max-time', str(timeout),
                    '--proto', '=http,https' if parsed.hostname in ('127.0.0.1', 'localhost', '::1') else '=https',
                    '--request', 'GET' if metadata_only else 'POST', '--write-out', '\n%{http_code}',
                    '--config', '-', target,
                ], input='\n'.join(config_lines) + '\n', capture_output=True, text=True, timeout=timeout + 5)
                if curl.returncode:
                    raise ValueError(curl.stderr.strip() or 'curl request failed')
                response_body, _, response_status = curl.stdout.rpartition('\n')
                if not response_status.isdigit():
                    raise ValueError('Invalid curl response status')
                if int(response_status) >= 300:
                    raise urllib.error.HTTPError(target, int(response_status), 'Request failed', {},
                                                 io.BytesIO(response_body.encode()))
                result = json.loads(response_body)
            if provider == 'gemini':
                if (not isinstance(result, dict) or not isinstance(result.get('name'), str)
                        or not result['name'].startswith('models/')
                        or 'generateContent' not in result.get('supportedGenerationMethods', [])):
                    raise ValueError('The selected model does not report generateContent support')
            elif provider == 'exaone':
                if (not isinstance(result, dict) or not isinstance(result.get('data'), list)
                        or not any(isinstance(item, dict) and item.get('id') == model for item in result['data'])):
                    raise ValueError('The selected EXAONE model is not available in the model list')
            else:
                result = inference_response(provider, result)
                validate_response(result, 'llm')
                if result['choices'][0].get('finish_reason') != 'stop':
                    raise ValueError('Incomplete inference response')
        except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.TimeoutExpired) as error:
            if isinstance(error, urllib.error.HTTPError) and error.code == 429:
                print('HTTP 429: 사용량 제한으로 검증을 건너뛰고 입력값을 유지합니다. 설정 저장을 계속합니다.')
                return connection
            detail = f'{type(error).__name__}: {error}'
            if isinstance(error, urllib.error.HTTPError):
                detail = f'HTTP {error.code}: {error.reason}'
                try:
                    failure = json.loads(error.read(16384)).get('error', {})
                    if isinstance(failure, dict):
                        status = failure.get('status') or failure.get('type') or failure.get('code') or ''
                        message = failure.get('message') or error.reason
                        detail = f'HTTP {error.code} {status}: {message}'
                except (OSError, ValueError, AttributeError):
                    pass
            if secret:
                detail = detail.replace(secret, '[REDACTED]')
            detail = re.sub(r'AIza[0-9A-Za-z_-]+', '[REDACTED]', detail)
            detail = re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', detail)[:800]
            print(f'API 검증 실패: {detail}')
            if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) or isinstance(getattr(error, 'reason', None), TimeoutError):
                print('서버 응답 또는 네트워크 지연으로 검증을 마치지 못했습니다. 키의 유효성은 아직 확인되지 않았습니다.')
            else:
                print('공급자·모델·URL·키를 확인해주세요.')
            print('엔터로 직전 입력값을 유지하여 다시 검증할 수 있습니다.')
            continue
        if provider == 'exaone':
            print('EXAONE 키 인증 및 모델 목록 조회가 완료되었습니다. 실제 답변 생성과 JSON 출력은 검증하지 않았습니다.')
        else:
            print('Gemini 키 인증 및 모델 정보 조회가 완료되었습니다.' if provider == 'gemini'
                  else '프론티어 API 검증이 완료되었습니다.')
        return connection


def frontier_embedding(existing, role):
    """Validate BGE-M3 credentials, allowing settings to be saved on HTTP 429."""
    existing = dict(existing)
    while True:
        if model_choice(f'Mem0 embedding {role} provider', ('cloudflare', 'local'), 'cloudflare') == 'local':
            return None
        match = re.search(r'/accounts/([0-9a-fA-F]{32})/', existing.get('api_url') or '')
        previous_account = match.group(1) if match else ''
        account = input(f'Cloudflare Account ID [{previous_account}]: ').strip() or previous_account
        secret = input('Cloudflare API token (화면에 표시됩니다; 엔터: 기존 키 유지): ').strip() or existing.get('api_key')
        if not re.fullmatch(r'[0-9a-fA-F]{32}', account) or not secret:
            print('32자리 Cloudflare Account ID와 API 토큰을 입력해주세요.')
            continue
        connection = {'provider': 'cloudflare', 'model': '@cf/baai/bge-m3', 'api_key': secret,
                      'api_url': f'https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1/embeddings'}
        existing = connection
        try:
            target, headers, body = embedding_request(connection, {'input': 'ping'})
            print('Cloudflare BGE-M3 검증 중입니다. 최대 10초 기다립니다...', flush=True)
            # Use OS-verified TLS like local validation; pass the token via stdin, not argv.
            result = subprocess.run([
                'curl', '--disable', '--fail', '--silent', '--show-error', '--max-time', '10',
                '--proto', '=https', '--request', 'POST', target,
                '--header', 'Content-Type: application/json', '--data', json.dumps(body),
                '--config', '-', '--write-out', '\n%{http_code}',
            ], input='header = ' + json.dumps('Authorization: Bearer ' + secret) + '\n',
                capture_output=True, text=True, timeout=15)
            response_body, _, response_status = result.stdout.rpartition('\n')
            if result.returncode == 22 and response_status == '429':
                print('HTTP 429: 사용량 제한으로 검증을 건너뛰고 입력값을 유지합니다. 설정 저장을 계속합니다.')
                return connection
            if result.returncode:
                raise ValueError(result.stderr.strip() or 'Cloudflare curl request failed')
            validate_response(json.loads(response_body), 'embedding')
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
            detail = f'{type(error).__name__}: {error}'.replace(secret, '[REDACTED]')
            detail = re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', detail)[:800]
            print(f'Cloudflare 검증 실패: {detail}')
            if 'certificate' in detail.lower() or 'SSL' in detail:
                print('TLS 인증서 문제입니다. 사내 CA와 OS 신뢰 저장소를 확인해주세요. 키의 유효성은 아직 확인되지 않았습니다.')
            else:
                print('Account ID·API 토큰·Workers AI 권한을 확인해주세요.')
            print('엔터로 재시도하거나 local을 입력해 로컬 임베딩으로 전환합니다.')
            continue
        print('Cloudflare BGE-M3 인증 및 1024차원 검증이 완료되었습니다.')
        return connection


def mem0_model_settings(data):
    """Check provider-specific settings for legacy Mem0 configurations."""
    for role in ('primary', 'secondary'):
        suffix = '_secondary' if role == 'secondary' else ''
        existing = inference_connection(data, secondary=role == 'secondary')
        source = model_choice(f'Mem0 inference {role} 모델 종류', ('local', 'frontier'), 'frontier')
        if source == 'frontier':
            connection = frontier_inference(existing, role)
            for key, value in connection.items():
                data['inference_' + key + suffix] = value
        else:
            key = 'inference_api_url' + suffix
            data[key] = mem0_api_url(
                f'Mem0 inference {role} API URL', 'http://HOST:1234/v1/chat/completions',
                {'messages': [{'role': 'user', 'content': 'ping'}], 'max_tokens': 64},
                existing['api_url'] if existing['provider'] == 'local' else None)
            # Missing provider means local, preserving the legacy settings format.
            for field in ('provider', 'model', 'api_key'):
                data.pop('inference_' + field + suffix, None)
    print('Embedding은 BGE-M3와 1024차원을 유지합니다.')
    for role in ('primary', 'secondary'):
        suffix = '_secondary' if role == 'secondary' else ''
        existing = embedding_connection(data, secondary=role == 'secondary')
        source = model_choice(f'Mem0 embedding {role} 모델 종류', ('local', 'frontier'), 'frontier')
        connection = frontier_embedding(existing, role) if source == 'frontier' else None
        if connection is not None:
            for key, value in connection.items():
                data['embedding_' + key + suffix] = value
        else:
            data['embedding_api_url' + suffix] = mem0_api_url(
                f'Mem0 embedding {role} API URL', 'http://HOST:1234/v1/embeddings',
                {'input': 'ping'}, existing['api_url'] if existing['provider'] == 'local' else None,
                response_kind='embedding')
            for field in ('provider', 'model', 'api_key'):
                data.pop('embedding_' + field + suffix, None)
    return data


def litellm_model_settings(data):
    """Validate both model routes before replacing the stored connection settings."""
    existing = data.get('litellm', {})
    default_url = existing.get('base_url', '')
    hint = f' [{default_url}]' if default_url else ' (e.g. http://HOST:4000/v1)'
    url = input(f'Mem0 LiteLLM API base URL{hint}: ').strip() or default_url
    saved_key = existing.get('api_key', '') if url == default_url else ''
    hint = ' (Enter to keep existing)' if saved_key else ''
    key = getpass(f'Mem0 LiteLLM virtual API key{hint}: ').strip() or saved_key
    base, key = litellm_connection({'base_url': url, 'api_key': key})
    default_model = litellm_inference_model({'inference_model': 'ofm-kilo-auto', **existing})
    inference_model = input(f'Mem0 LiteLLM chat model or router group [{default_model}]: ').strip() or default_model

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    headers = {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}
    for endpoint, kind, payload in (
            ('/chat/completions', 'llm', {'model': inference_model,
                'messages': [{'role': 'user', 'content': 'Reply with OK.'}],
                'max_tokens': 64, 'reasoning_effort': 'none'}),
            ('/embeddings', 'embedding', {'model': LITELLM_EMBEDDING_MODEL,
                'input': ['ping'], 'encoding_format': 'float'})):
        request = urllib.request.Request(base + endpoint, json.dumps(payload).encode(), headers)
        try:
            with opener.open(request, timeout=30) as response:
                validate_response(json.load(response), kind)
        except urllib.error.HTTPError as error:
            raise ValueError(f'LiteLLM {endpoint} returned HTTP {error.code}. '
                             f'Check access to {payload["model"]}.') from None
        except OSError:
            raise ValueError(f'Could not reach LiteLLM {endpoint}. Check the base URL and network.') from None

    for kind in ('inference', 'embedding'):
        for field in ('provider', 'api_url', 'model', 'api_key'):
            for suffix in ('', '_secondary'):
                data.pop(f'{kind}_{field}{suffix}', None)
    data['litellm'] = {**existing, 'base_url': base, 'api_key': key, 'inference_model': inference_model}
    print('LiteLLM chat and 1024-dimensional embeddings validated.')
    return data


def llm_settings():
    """Update only model connection settings in an existing Mem0 configuration."""
    if not MEM0_CONFIG.is_file():
        raise RuntimeError('No Mem0 configuration found. Run setup.sh first.')
    data = litellm_model_settings(json.loads(MEM0_CONFIG.read_text()))
    write(MEM0_CONFIG, json.dumps(data, indent=2) + '\n')


def mem0_settings():
    """Collect persistent Oracle and model API connection settings interactively."""
    if MEM0_CONFIG.exists():
        data = json.loads(MEM0_CONFIG.read_text())
        if 'wallet_password' not in data:
            data['wallet_password'] = getpass('Oracle wallet password (leave blank for auto-login wallet): ')
        litellm_model_settings(data)
        write(MEM0_CONFIG, json.dumps(data, indent=2) + '\n')
        return
    wallet = pathlib.Path(input('Oracle wallet directory: ').strip()).expanduser()
    if not wallet.is_dir() or not (wallet / 'tnsnames.ora').is_file():
        raise RuntimeError('Wallet directory must contain tnsnames.ora.')
    username = input('Oracle database username: ').strip()
    password = getpass('Oracle database password: ')
    alias = input('Oracle TNS alias: ').strip()
    wallet_password = getpass('Oracle wallet password (leave blank for auto-login wallet): ')
    model_settings = litellm_model_settings({})
    if not username or not password or not re.fullmatch(r'[A-Za-z0-9_.-]+', alias):
        raise RuntimeError('Username, password and a simple TNS alias are required.')
    if not re.search(rf'(?mi)^\s*{re.escape(alias)}\s*=', (wallet / 'tnsnames.ora').read_text()):
        raise RuntimeError(f'TNS alias {alias!r} was not found in tnsnames.ora.')
    write(MEM0_CONFIG, json.dumps({
        'wallet_dir': str(wallet.resolve()), 'username': username,
        'password': password, 'tns_alias': alias, 'wallet_password': wallet_password,
        **model_settings,
    }, indent=2) + '\n')


def configure_mem0_retry(command):
    """Use the Linux user service manager to resume work after login and outages."""
    if sys.platform != 'linux' or not shutil.which('systemctl'):
        return
    probe = subprocess.run(['systemctl', '--user', 'show-environment'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if probe.returncode:
        print('Mem0 retry timer unavailable: no systemd user manager; session hooks remain active.')
        return
    units = pathlib.Path(os.environ.get('XDG_CONFIG_HOME') or HOME / '.config') / 'systemd/user'
    log = str(ROOT / 'mem0-sessions/worker.log').replace('%', '%%')
    write(units / 'codex-mem0-retry.service',
          '[Unit]\nDescription=Retry queued Codex Mem0 sessions\n'
          '[Service]\nType=oneshot\nUMask=0077\n'
          f'ExecStart={command.replace("%", "%%")} --drain\n'
          f'StandardOutput=append:{log}\nStandardError=append:{log}\n')
    write(units / 'codex-mem0-retry.timer',
          '[Unit]\nDescription=Resume Codex Mem0 work after login and connection failures\n'
          '[Timer]\nOnStartupSec=1min\nOnUnitInactiveSec=2min\n'
          '[Install]\nWantedBy=timers.target\n')
    (ROOT / 'mem0-sessions').mkdir(parents=True, exist_ok=True, mode=0o700)
    subprocess.run(['systemctl', '--user', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', '--user', 'enable', '--now', 'codex-mem0-retry.timer'], check=True)


def configure_mem0_hooks():
    command = shlex.quote(launcher('mem0-session', [sys.executable, str(BUNDLE / 'mem0_session.py')]))
    path = CODEX / 'hooks.json'
    doc = json.loads(path.read_text()) if path.exists() else {}
    hooks = doc.setdefault('hooks', {})
    for event in ('SessionStart', 'Stop', 'SessionEnd'):
        groups = hooks.setdefault(event, [])
        for group in groups:
            group['hooks'] = [h for h in group['hooks'] if h.get('command') != command]
        groups[:] = [group for group in groups if group['hooks']]
        group = {'hooks': [{'type': 'command', 'command': command, 'timeout': 3}]}
        if event == 'SessionStart':
            group['matcher'] = 'startup|resume'
        groups.append(group)
    write(path, json.dumps(doc, indent=2) + '\n')
    if antigravity_detected(HOME):
        plugin_dir = agy_plugin_dir(HOME)
        for parent in (HOME / '.gemini', HOME / '.gemini/config', HOME / '.gemini/config/plugins', plugin_dir):
            if parent.is_symlink():
                raise RuntimeError(f'Refusing to write Antigravity hooks through symlink: {parent}')
        if not (plugin_dir / 'plugin.json').exists():
            write_agy_manifest(plugin_dir)
        agy_hooks_path = plugin_dir / 'hooks.json'
        agy_doc = json.loads(agy_hooks_path.read_text()) if agy_hooks_path.exists() else {}
        handler = {'type': 'command', 'command': command, 'timeout': 3}
        agy_doc['codex-toolkit-mem0'] = {
            'SessionStart': [dict(handler)],
            'Stop': [dict(handler)],
        }
        write(agy_hooks_path, json.dumps(agy_doc, indent=2) + '\n')
    configure_mem0_retry(command)


def remove_claude_mem():
    """Remove only claude-mem entries managed by this toolkit; retain its data for recovery."""
    doc = config()
    servers = table(doc, 'mcp_servers')
    for name in list(servers):
        entry = servers[name]
        raw = json.dumps(entry.unwrap() if hasattr(entry, 'unwrap') else entry)
        if name == 'claude_mem' or 'claude-mem' in raw:
            del servers[name]
    plugins = doc.get('plugins', {})
    for name in list(plugins):
        if 'claude-mem' in name:
            del plugins[name]
    save_config(doc)


def verify_proxy():
    manifest = HOME / '.headroom/deploy/codex-toolkit/manifest.json'
    data = json.loads(manifest.read_text())
    # A detached process alone does not meet the "after reboot without activation" goal.
    if data.get('supervisor_kind') not in {'service', 'task', 'launchd', 'cron', 'systemd'}:
        raise RuntimeError('Headroom has no supported persistent supervisor on this host.')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open('http://127.0.0.1:18787/health', timeout=10) as response:
        health = json.load(response)
    if health.get('deployment', {}).get('profile') != 'codex-toolkit':
        raise RuntimeError('Port 18787 does not belong to the requested Headroom profile.')
    doc = config()
    if doc.get('model_provider') != 'headroom':
        raise RuntimeError('Headroom installer did not route the Codex provider.')
    provider = doc.get('model_providers', {}).get('headroom')
    if not provider or not provider.get('base_url', '').startswith('http://127.0.0.1:18787/'):
        raise RuntimeError('Unexpected Headroom provider base URL.')
    # User will log in AFTER setup. Upstream cannot auto-detect OAuth yet.
    # Keep both keys INSIDE upstream's managed marker, so uninstall removes them.
    text = CONFIG.read_text()
    pattern = r'(?m)^\[model_providers\.headroom\][^\n]*\n'
    match = re.search(pattern, text)
    if not match:
        raise RuntimeError('Unknown Headroom table layout; refusing an ambiguous edit.')
    tail = text[match.end():]
    next_table = re.search(r'(?m)^\[', tail)
    boundary = next_table.start() if next_table else len(tail)
    section = re.sub(r'(?m)^[ \t]*(requires_openai_auth|wire_api)[ \t]*=.*\n?', '', tail[:boundary])
    updated = text[:match.end()] + 'requires_openai_auth = true\nwire_api = "responses"\n' + section + tail[boundary:]
    tomlkit.parse(updated)
    write(CONFIG, updated)


def direct_provider():
    doc = config()
    if doc.get('model_provider') == 'headroom':
        del doc['model_provider']
    if 'openai_base_url' in doc and '127.0.0.1:18787' in str(doc['openai_base_url']):
        del doc['openai_base_url']
    providers = doc.get('model_providers')
    if providers and 'headroom' in providers:
        del providers['headroom']
    save_config(doc)


def validate():
    state, doc = read_state(), config()
    managed = ['serena', 'headroom', 'mem0']
    excluded = {'graft', 'kubernetes', 'context7'}
    if excluded & set(doc.get('mcp_servers', {})):
        raise RuntimeError('Excluded MCP servers remain configured.')
    for name in managed:
        entry = doc['mcp_servers'][name]
        if not os.path.isabs(entry['command']) or not os.access(entry['command'], os.X_OK):
            raise RuntimeError(f'Missing executable for {name}')
    headroom = doc['mcp_servers']['headroom']
    if headroom.get('env', {}).get('HEADROOM_MODE') != 'token' or \
            headroom.get('env', {}).get('HEADROOM_SAVINGS_PROFILE') != 'balanced':
        raise RuntimeError('Headroom token mode must use the balanced profile.')
    if headroom.get('env', {}).get('HEADROOM_MCP_READ') != 'on':
        raise RuntimeError('Headroom file read cache must be enabled.')
    if (CODEX / 'AGENTS.md').stat().st_size > int(doc.get('project_doc_max_bytes', 32768)):
        raise RuntimeError('Global AGENTS.md exceeds instruction byte budget.')
    if state.get('agy_plugin_configured'):
        plugin_dir = agy_plugin_dir(HOME)
        manifest = json.loads((plugin_dir / 'plugin.json').read_text())
        if manifest.get('name') != AGY_PLUGIN_NAME:
            raise RuntimeError('Invalid Antigravity plugin manifest name.')
        agy_mcp = json.loads((plugin_dir / 'mcp_config.json').read_text()).get('mcpServers', {})
        if excluded & set(agy_mcp):
            raise RuntimeError('Excluded MCP servers remain configured in Antigravity.')
        for name in managed:
            entry = agy_mcp[name]
            if not os.path.isabs(entry['command']) or not os.access(entry['command'], os.X_OK):
                raise RuntimeError(f'Missing Antigravity MCP executable for {name}')
        agy_headroom = agy_mcp['headroom'].get('env', {})
        if agy_headroom.get('HEADROOM_MODE') != 'token' or agy_headroom.get('HEADROOM_SAVINGS_PROFILE') != 'balanced':
            raise RuntimeError('Antigravity Headroom token mode must use the balanced profile.')
        if agy_headroom.get('HEADROOM_MCP_READ') != 'on':
            raise RuntimeError('Antigravity Headroom file read cache must be enabled.')
        agy_rules = plugin_dir / 'rules/AGENTS.md'
        if not agy_rules.is_file() or agy_rules.stat().st_size > AGY_RULE_MAX_BYTES:
            raise RuntimeError('Antigravity plugin AGENTS.md is missing or exceeds 24 KB rule budget.')
        if state.get('mem0_install') == 'configured':
            agy_hooks = json.loads((plugin_dir / 'hooks.json').read_text()).get('codex-toolkit-mem0', {})
            for event in ('SessionStart', 'Stop'):
                if not agy_hooks.get(event):
                    raise RuntimeError(f'Missing Antigravity Mem0 hook for {event}')
    print('PASS: TOML, managed MCP executable paths, global instruction size.')
    for key in ['mem0_install', 'headroom_runtime']:
        print(f'{key}: {state.get(key, "not completed")}')
    if not MEM0_CONFIG.exists():
        print('PENDING: Mem0 Oracle connection has not been configured.')
    print('NOT CHECKED here: Codex login, actual inference, Mem0 writes/searches and IDE behavior.')


def final_status():
    """Print the MCP configuration that setup has just validated."""
    state = read_state()
    if state.get('headroom_runtime') != 'mcp-only':
        raise RuntimeError('Headroom is not configured for MCP-only operation.')
    doc = config()
    for name in ['serena', 'headroom', 'mem0']:
        enabled = doc['mcp_servers'][name].get('enabled', True)
        print(f"MCP {name}: {'enabled' if enabled else 'disabled'}")
    hardware = state.get('headroom_hardware', {})
    print(f"Headroom: MCP-only, token mode, balanced profile; backend={hardware.get('backend', 'onnx_cpu')}, read cache enabled.")
    print('Excluded MCPs: graft, kubernetes, context7.')
    if state.get('agy_plugin_configured'):
        print('Antigravity plugin codex-toolkit: enabled (MCP serena/headroom/mem0, rules, Mem0 hooks).')


def mcp_probe(name, entry, workdir, stderr=subprocess.DEVNULL):
    """Initialize + tools/list only: never invoke cluster or memory write tools."""
    q = queue.Queue()
    env = os.environ.copy()
    env.update(entry.get('env', {}))
    proc = subprocess.Popen([entry['command'], *entry.get('args', [])],
        cwd=entry.get('cwd') or workdir, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=stderr, text=True, start_new_session=True)
    def reader():
        for line in proc.stdout:
            try:
                q.put(json.loads(line))
            except json.JSONDecodeError:
                q.put({'protocol_error': True})
        q.put({'eof': True})
    threading.Thread(target=reader, daemon=True).start()
    def send(obj):
        proc.stdin.write(json.dumps(obj) + '\n')
        proc.stdin.flush()
    def wait_response(request_id, seconds=120):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                msg = q.get(timeout=max(.01, end - time.monotonic()))
            except queue.Empty:
                raise TimeoutError('MCP response timeout') from None
            if msg.get('eof') or msg.get('protocol_error'):
                raise RuntimeError('invalid stdio stream or early exit')
            if msg.get('method') and 'id' in msg:
                if msg['method'] == 'roots/list':
                    send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'roots': [
                        {'uri': pathlib.Path(workdir).as_uri(), 'name': pathlib.Path(workdir).name}]}})
                else:
                    send({'jsonrpc': '2.0', 'id': msg['id'], 'error': {'code': -32601, 'message': 'Not supported by diagnostic client'}})
            elif msg.get('id') == request_id:
                if 'error' in msg:
                    raise RuntimeError('server returned JSON-RPC error')
                return msg['result']
        raise TimeoutError('MCP response timeout')
    try:
        send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2024-11-05', 'capabilities': {'roots': {'listChanged': False}},
            'clientInfo': {'name': 'codex-toolkit-doctor', 'version': '1.0'}}})
        wait_response(1, float(entry.get('startup_timeout_sec', 120)))
        send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
        result = wait_response(2)
        count = len(result.get('tools', []))
        print(f'PASS {name}: MCP handshake and {count} tool definitions')
        return count
    finally:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        except ProcessLookupError:
            pass


def doctor():
    validate()
    failures = 0
    for name, entry in config().get('mcp_servers', {}).items():
        if not entry.get('command') or not entry.get('enabled', True):
            continue
        print(f'Checking {name}...', flush=True)
        try:
            mcp_probe(name, entry, os.getcwd())
        except Exception as exc:
            print(f'FAIL {name}: {type(exc).__name__}: {exc}')
            failures += 1
    headroom = config().get('mcp_servers', {}).get('headroom', {})
    if headroom.get('enabled', True) and (BUNDLE / 'headroom_setup.py').exists():
        hardware = read_state().get('headroom_hardware', {})
        try:
            subprocess.run([str(ROOT / 'uv-tools/headroom-ai/bin/python'),
                str(BUNDLE / 'headroom_setup.py'), 'verify',
                hardware.get('backend', 'onnx_cpu'), hardware.get('torch_backend') or 'cpu'],
                check=True, timeout=300, env=dict(os.environ, **headroom.get('env', {})))
            print('PASS Headroom: real ML inference, MCP compression/retrieval and read cache.')
        except (subprocess.SubprocessError, OSError) as exc:
            print(f'FAIL Headroom execution: {exc}')
            failures += 1
    print('Plugin-bundled MCP/hook status must also be checked with Codex /mcp and /hooks.')
    if read_state().get('headroom_runtime') == 'configured':
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open('http://127.0.0.1:18787/health', timeout=5) as r:
                assert json.load(r).get('deployment', {}).get('profile') == 'codex-toolkit'
            print('PASS Headroom profile health (inference/token savings not tested).')
        except Exception:
            print('FAIL Headroom health'); failures += 1
    return 1 if failures else 0


def main():
    cmd, *args = sys.argv[1:]
    if cmd == 'state-get':
        print(read_state().get(args[0], ''))
    elif cmd == 'state-init':
        state = read_state()
        state.update(headroom_mode=os.environ['CT_HEADROOM_MODE'])
        save_state(state)
    elif cmd == 'record-packages':
        state = read_state()
        state['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        state['ponytail_commit'] = subprocess.check_output(['git', '-C', str(ROOT / 'repos/ponytail'), 'rev-parse', 'HEAD'], text=True).strip()
        save_state(state)
    elif cmd == 'status':
        state = read_state(); state[args[0]] = args[1]; save_state(state)
    elif cmd == 'headroom-hardware':
        state = read_state()
        state['headroom_hardware'] = json.loads(args[0])
        save_state(state)
    elif cmd == 'configure': configure()
    elif cmd == 'mem0-settings': mem0_settings()
    elif cmd == 'llm-settings': llm_settings()
    elif cmd == 'mem0-hooks': configure_mem0_hooks()
    elif cmd == 'remove-claude-mem': remove_claude_mem()
    elif cmd == 'verify-proxy': verify_proxy()
    elif cmd == 'direct-provider': direct_provider()
    elif cmd == 'validate': validate()
    elif cmd == 'final-status': final_status()
    elif cmd == 'doctor': return doctor()
    else: raise RuntimeError(f'Unknown command {cmd}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
