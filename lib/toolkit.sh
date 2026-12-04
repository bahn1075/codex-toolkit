#!/usr/bin/env bash
# Shared implementation. sudo is used only to install missing Linux build tools.
# No eval, shell-wide package upgrades or hook-trust bypass.
CT_HOME="$HOME/.codex"
CT_ROOT="$CT_HOME/toolkit"
CT_BACKUPS="$HOME/.codex-backups"
CT_FAILURES=0
CT_LOCK_HELD=0
CT_STAGE=preflight
CT_PY=''
CT_HEADROOM_MODE=${CT_HEADROOM_MODE:-}
# Honor trusted OS roots, including enterprise roots, on old and new uv versions.
export UV_SYSTEM_CERTS=${UV_SYSTEM_CERTS:-true}
export UV_NATIVE_TLS=${UV_NATIVE_TLS:-$UV_SYSTEM_CERTS}
# npm lifecycle scripts can download through Node directly, outside npm's CA settings.
if [ "$(uname -s)" = Linux ] && [ -z "${NODE_EXTRA_CA_CERTS:-}" ]; then
  for ct_ca in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt; do
    if [ -f "$ct_ca" ]; then export NODE_EXTRA_CA_CERTS="$ct_ca"; break; fi
  done
fi

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
note() { printf '\n%s\n' "$*"; }
usage() {
  cat <<'EOF'
Usage: bash setup.sh [--update] | bash setup.sh --llm | bash setup.sh --resume | bash setup.sh --status
Default: preserve ~/.codex, install/update Codex and Antigravity CLI (agy), and configure toolkit tools and Superpowers.
--update: update and repair toolkit components using existing Mem0 settings without model input.
Tool policy: prefer an equivalent command-line tool, with Headroom, Serena and Mem0 available.
--llm: validate and save LiteLLM settings, then refresh the Mem0 worker.
--resume: refresh the Mem0 worker and resume its queue with the saved settings.
--status (alias: --stat): show toolkit, LiteLLM and Mem0 worker status.
Setup stops your running Codex processes. Close Codex app and VS Code before running.
Do not run with sudo.
Optional environment settings (first installation):
  CT_HEADROOM_MODE=mcp             Headroom is available only as an MCP tool
  CT_AUTH=chatgpt                 this bundle uses manual ChatGPT login
Mem0 uses Oracle AI Vector Search and LiteLLM. Setup prompts for the Oracle wallet,
database credentials, LiteLLM base URL and virtual API key;
secrets stay in ~/.codex/mem0.json (mode 600) and are never written to install-state or logs.
EOF
}
toolkit_status() {
  local ct_python="$CT_ROOT/venv/bin/python"
  [ -x "$ct_python" ] || ct_python=$(command -v python3) || die 'Python 3 is required for status.'
  "$ct_python" "$SCRIPT_DIR/lib/status.py"
}
prepare_mem0_update() {
  [ "${CODEX_HOME:-$CT_HOME}" = "$CT_HOME" ] || die 'Custom CODEX_HOME detected; this bundle targets ~/.codex.'
  CT_PY="$CT_ROOT/venv/bin/python"
  [ -x "$CT_PY" ] && [ -f "$CT_HOME/mem0.json" ] || die 'Existing toolkit and Mem0 configuration required. Run setup.sh first.'
  acquire_lock
}
refresh_mem0_bundle() {
  if [ "$SCRIPT_DIR" != "$CT_ROOT/bundle" ]; then
    local ct_file ct_tmp
    # Hooks and the retry timer can start from the installed bundle during this update.
    for ct_file in model_api.py mem0_mcp.py mem0_session.py configure.py toolkit.sh; do
      ct_tmp=$(mktemp "$CT_ROOT/bundle/lib/.$ct_file.XXXXXX")
      if ! cp "$SCRIPT_DIR/lib/$ct_file" "$ct_tmp" || ! mv "$ct_tmp" "$CT_ROOT/bundle/lib/$ct_file"; then
        unlink "$ct_tmp"
        die "Could not refresh installed Mem0 file: $ct_file"
      fi
    done
  fi
}
resume_mem0_worker() {
  CT_STAGE=mem0-resume
  refresh_mem0_bundle
  "$CT_PY" "$CT_ROOT/bundle/lib/mem0_session.py" --resume
}
resume_mem0() {
  prepare_mem0_update
  resume_mem0_worker
}
configure_llm() {
  prepare_mem0_update
  CT_STAGE=llm-settings
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" llm-settings
  resume_mem0_worker
}
build_tools_available() {
  command -v make >/dev/null \
    && { command -v cc >/dev/null || command -v gcc >/dev/null; } \
    && { command -v c++ >/dev/null || command -v g++ >/dev/null; }
}
ensure_build_tools() {
  build_tools_available && return 0
  if [ "$(uname -s)" = Darwin ]; then
    die 'C/C++ compiler and make are required. Install Xcode Command Line Tools with xcode-select --install, then rerun setup.sh.'
  fi
  command -v sudo >/dev/null || die 'sudo is required to install missing Linux build tools.'
  note 'Installing missing Linux C/C++ build tools (sudo may request your password).'
  if command -v apt-get >/dev/null; then
    sudo apt-get update || die 'Could not refresh apt package indexes.'
    sudo apt-get install -y build-essential || die 'Could not install build-essential.'
  elif command -v dnf >/dev/null; then
    sudo dnf install -y make gcc gcc-c++ || die 'Could not install Linux build tools with dnf.'
  elif command -v yum >/dev/null; then
    sudo yum install -y make gcc gcc-c++ || die 'Could not install Linux build tools with yum.'
  elif command -v pacman >/dev/null; then
    sudo pacman -S --needed --noconfirm base-devel || die 'Could not install base-devel.'
  elif command -v zypper >/dev/null; then
    sudo zypper --non-interactive install make gcc gcc-c++ || die 'Could not install Linux build tools with zypper.'
  elif command -v apk >/dev/null; then
    sudo apk add build-base || die 'Could not install build-base.'
  else
    die 'No supported Linux package manager found. Install build tools (make and C/C++ compilers), then rerun setup.sh.'
  fi
  hash -r
  build_tools_available || die 'Build tools installation finished, but make or C/C++ compilers are still missing from PATH.'
}
preflight() {
  case "$(uname -s)" in Darwin|Linux) ;; *) die 'Only macOS and Linux are supported.' ;; esac
  local ct_uid ct_attempt
  ct_uid=$(id -u)
  [ "$ct_uid" != 0 ] || die 'Run as your normal user, not root/sudo.'
  [ "${CODEX_HOME:-$CT_HOME}" = "$CT_HOME" ] || die 'Custom CODEX_HOME detected. This bundle targets ~/.codex; unset it before setup.'
  [ "${CT_AUTH:-chatgpt}" = chatgpt ] || die 'This bundle is configured for ChatGPT login.'
  case "$HOME" in /*) ;; *) die 'HOME must be absolute.' ;; esac
  [ "$HOME" != / ] || die 'Refusing root HOME.'
  case "$HOME$SCRIPT_DIR" in *$'\n'*|*$'\r'*) die 'Newlines in paths are unsupported.' ;; esac
  case "$SCRIPT_DIR/" in
    "$CT_ROOT/bundle/") ;;
    "$CT_HOME/"*) die 'Extract this bundle outside ~/.codex before setup.' ;;
  esac
  [ ! -L "$CT_HOME" ] || die '~/.codex is a symlink; resolve its intended target before setup.'
  if [ "${1:-}" = --stop-codex ]; then
    pkill -u "$ct_uid" -x codex || [ "$?" -eq 1 ] || die 'Could not terminate running Codex processes.'
    for ct_attempt in 1 2 3 4 5; do
      pgrep -u "$ct_uid" -x codex >/dev/null 2>&1 || break
      sleep 1
    done
  fi
  if command -v pgrep >/dev/null && pgrep -u "$ct_uid" -x codex >/dev/null 2>&1; then
    die 'A codex process is running. Close Codex/VS Code sessions and run again.'
  fi
  for ct_cmd in brew curl git bun; do
    command -v "$ct_cmd" >/dev/null || die "Required command missing: $ct_cmd"
  done
  CT_SYSTEM_PY=$(command -v python3 || true)
  CT_BREW=$(command -v brew)
  CT_PREFIX=$("$CT_BREW" --prefix)
  export PATH="$HOME/.local/bin:$CT_PREFIX/bin:$CT_PREFIX/sbin:$PATH"
  if ! command -v uv >/dev/null; then
    note 'Installing missing uv with Homebrew.'
    "$CT_BREW" install uv || die 'Could not install uv with Homebrew.'
    hash -r
  fi
  CT_UV=$(command -v uv) || die 'uv installation finished, but uv is still missing from PATH.'
  ensure_build_tools
}
acquire_lock() {
  mkdir "$HOME/.codex-toolkit-setup.lock" 2>/dev/null || die 'Setup/update lock exists. Check for an active installer before removing the stale lock.'
  CT_LOCK_HELD=1
  trap cleanup EXIT
  trap 'printf "ERROR in stage %s (line %s). Re-run setup.sh --update after fixing it.\n" "$CT_STAGE" "$LINENO" >&2' ERR
}
cleanup() {
  if [ "$CT_LOCK_HELD" = 1 ]; then rmdir "$HOME/.codex-toolkit-setup.lock" 2>/dev/null || true; fi
}
remove_homebrew_codex() {
  if "$CT_BREW" list --formula codex >/dev/null 2>&1; then "$CT_BREW" uninstall --formula codex; fi
  if "$CT_BREW" list --cask codex >/dev/null 2>&1; then "$CT_BREW" uninstall --cask codex; fi
}
python_compatible() {
  "$1" -c 'import ctypes, sqlite3, ssl, sys, tomllib, venv
if not (3, 11) <= sys.version_info[:2] < (3, 14):
    sys.exit(1)
ssl.create_default_context()' >/dev/null 2>&1
}
select_python() {
  if [ -d "$CT_ROOT/venv" ]; then
    CT_BOOT_PY="$CT_ROOT/venv/bin/python"
    python_compatible "$CT_BOOT_PY" \
      || die 'Existing toolkit venv needs a working Python 3.11–3.13 with SSL, sqlite3 and ctypes. Preserve it and repair its base Python before retrying.'
  else
    CT_BOOT_PY=''
    for ct_candidate in "${CT_SYSTEM_PY:-}" python3 python3.13 python3.12 python3.11; do
      [ -n "$ct_candidate" ] || continue
      ct_python=$(command -v "$ct_candidate") || continue
      if python_compatible "$ct_python"; then CT_BOOT_PY="$ct_python"; break; fi
    done
    if [ -z "$CT_BOOT_PY" ]; then
      note 'No compatible Python 3.11–3.13 found; installing Homebrew Python 3.13.'
      "$CT_BREW" update
      "$CT_BREW" install python@3.13
      CT_BOOT_PY="$CT_PREFIX/opt/python@3.13/bin/python3.13"
      python_compatible "$CT_BOOT_PY" || die 'Homebrew Python 3.13 is unavailable or missing required modules.'
    fi
  fi
  note "Using Python: $CT_BOOT_PY"
}
bootstrap() {
  CT_STAGE=bootstrap
  select_python
  mkdir -p "$CT_ROOT/bin" "$CT_ROOT/repos" "$CT_ROOT/logs" "$CT_ROOT/bundle"
  # Keep the installer/update bundle available after the downloaded copy is removed.
  if [ "$SCRIPT_DIR" != "$CT_ROOT/bundle" ]; then
    (
      cd "$SCRIPT_DIR"
      for ct_file in setup.sh update.sh remove.sh README.md lib/*.py lib/*.sh tests/*.py docs/policy.md tools/mem0_import/*.py tools/mem0_import/*.sh tools/mem0_import/*.sql; do
        mkdir -p "$CT_ROOT/bundle/$(dirname -- "$ct_file")"
        cp "$SCRIPT_DIR/$ct_file" "$CT_ROOT/bundle/$ct_file"
      done
    )
  fi
  # Generated launchers must survive removal of the downloaded source directory.
  SCRIPT_DIR="$CT_ROOT/bundle"
  if [ ! -x "$CT_ROOT/venv/bin/python" ]; then
    "$CT_UV" venv --python "$CT_BOOT_PY" "$CT_ROOT/venv"
  fi
  "$CT_UV" pip install --python "$CT_ROOT/venv/bin/python" 'tomlkit>=0.13,<1'
  CT_PY="$CT_ROOT/venv/bin/python"
  export UV_TOOL_DIR="$CT_ROOT/uv-tools"
  export UV_TOOL_BIN_DIR="$CT_ROOT/bin"
  export PATH="$HOME/.local/bin:$CT_ROOT/bin:$CT_PREFIX/bin:$PATH"
  CT_HEADROOM_MODE=${CT_HEADROOM_MODE:-mcp}
  [ "$CT_HEADROOM_MODE" = mcp ] || die 'CT_HEADROOM_MODE must be mcp.'
  export CT_HEADROOM_MODE CT_PREFIX CT_UV
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" state-init
}
snapshot_configuration() {
  CT_STAGE=backup
  mkdir -p "$CT_BACKUPS"
  CT_BACKUP=$(mktemp -d "$CT_BACKUPS/update-$(date +%Y%m%d-%H%M%S)-XXXXXX")
  for ct_file in config.toml AGENTS.md hooks.json; do
    if [ -f "$CT_HOME/$ct_file" ]; then cp -p "$CT_HOME/$ct_file" "$CT_BACKUP/"; fi
  done
  if [ -d "$HOME/.gemini/config/plugins/codex-toolkit" ]; then
    cp -Rp "$HOME/.gemini/config/plugins/codex-toolkit" "$CT_BACKUP/agy-codex-toolkit"
  fi
  if [ -f "$CT_ROOT/install-state.json" ]; then cp -p "$CT_ROOT/install-state.json" "$CT_BACKUP/"; fi
  if [ -f "$CT_ROOT/npm/package-lock.json" ]; then cp "$CT_ROOT/npm/package-lock.json" "$CT_BACKUP/"; fi
}
install_packages() {
  CT_STAGE=packages
  install_codex
  install_agy
  # Official Python packages; isolated from the user's other uv tools.
  "$CT_UV" tool install --upgrade --python "$CT_BOOT_PY" serena-agent
  ct_headroom_hardware=$("$CT_PY" "$SCRIPT_DIR/lib/headroom_setup.py" install "$CT_BOOT_PY" "$CT_UV" "$CT_ROOT")
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" headroom-hardware "$ct_headroom_hardware"
  # Oracle AI Vector Search support is not yet in the PyPI 1.0.11 release.
  "$CT_UV" pip install --python "$CT_ROOT/venv/bin/python" --upgrade \
    'mem0ai @ git+https://github.com/mem0ai/mem0.git@c7ee362aff94a369af70f13f2b4f853f6793ff4c' \
    'mcp>=1,<2' 'oracledb>=2.2,<3'
  ct_repo="$CT_ROOT/repos/ponytail"
  if [ -d "$ct_repo/.git" ]; then
    [ -z "$(git -C "$ct_repo" status --porcelain)" ] || die 'Ponytail checkout has local changes; update stopped to preserve them.'
    [ "$(git -C "$ct_repo" remote get-url origin)" = 'https://github.com/dietrichgebert/ponytail.git' ] || die 'Unexpected Ponytail origin.'
    git -C "$ct_repo" pull --ff-only
  else
    git clone --depth 1 https://github.com/dietrichgebert/ponytail.git "$ct_repo"
  fi
  [ -s "$ct_repo/AGENTS.md" ] || die 'Ponytail AGENTS.md is missing; upstream layout changed.'
  "$CT_ROOT/bin/serena" init
  "$CT_ROOT/uv-tools/serena-agent/bin/python" "$SCRIPT_DIR/lib/serena_projects.py"
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" record-packages
}
install_codex() {
  note 'Installing/updating Codex with the official native installer.'
  remove_homebrew_codex
  CT_CODEX="$HOME/.local/bin/codex"
  curl -fsSL https://chatgpt.com/codex/install.sh | CODEX_NON_INTERACTIVE=1 sh
  [ -x "$CT_CODEX" ] || die "Native Codex binary is missing: $CT_CODEX"
  export CT_CODEX
  "$CT_CODEX" --version
}
install_agy() {
  note 'Installing/updating Antigravity CLI with the official native installer.'
  CT_AGY="$HOME/.local/bin/agy"
  local ct_agy_added=0 ct_stage
  if [ ! -e "$CT_AGY" ] && [ ! -L "$CT_AGY" ]; then
    ct_agy_added=1
    curl -fsSL https://antigravity.google/cli/install.sh | bash
  elif ! "$CT_AGY" update; then
    mkdir -p "$HOME/.local/bin"
    ct_stage=$(mktemp -d "$HOME/.local/bin/.agy-install.XXXXXX")
    if ! (
      mkdir -p "$ct_stage/home" "$ct_stage/bin"
      curl -fsSL https://antigravity.google/cli/install.sh | HOME="$ct_stage/home" bash -s -- --dir "$ct_stage/bin"
    ) || [ ! -x "$ct_stage/bin/agy" ]; then
      rm -rf "$ct_stage"
      die "Native Antigravity CLI binary update failed: $CT_AGY"
    fi
    mv -f "$ct_stage/bin/agy" "$CT_AGY"
    rm -rf "$ct_stage"
  fi
  [ -x "$CT_AGY" ] || die "Native Antigravity CLI binary is missing: $CT_AGY"
  export CT_AGY
  "$CT_AGY" --version
  if [ "$ct_agy_added" = 1 ] && [ -n "${CT_PY:-}" ] && [ -f "${SCRIPT_DIR:-}/lib/configure.py" ]; then
    "$CT_PY" "$SCRIPT_DIR/lib/configure.py" status agy_installed true
  fi
}
configure_core() {
  CT_STAGE=configuration
  note 'Applying shared CLI/IDE MCP config, global instructions and shell aliases.'
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" remove-claude-mem
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" configure
  "$CT_CODEX" mcp list
  # Use VS Code's official extension identifier. It shares ~/.codex/config.toml.
  if command -v code >/dev/null; then
    ct_extension_added=0
    if ct_extensions=$(code --list-extensions); then
      if printf '%s\n' "$ct_extensions" | grep -Fxi 'openai.chatgpt' >/dev/null; then
        note 'VS Code openai.chatgpt is already installed; VS Code manages its updates.'
        return 0
      fi
      ct_extension_added=1
    fi
    if ! code --install-extension openai.chatgpt --force; then
      printf '%s\n' 'VS Code extension installation failed; install/update it in VS Code.' >&2
      CT_FAILURES=$((CT_FAILURES + 1))
    elif [ "$ct_extension_added" = 1 ]; then
      "$CT_PY" "$SCRIPT_DIR/lib/configure.py" status vscode_extension_installed true
    fi
  fi
}
install_mem0() {
  CT_STAGE=mem0
  if [ ! -f "$CT_HOME/mem0.json" ]; then
    if [ "${1:-}" = --update ]; then
      note 'Mem0 connection setup is pending. Run bash setup.sh to configure it for the first time.'
      return
    fi
    note 'Configuring Mem0 with Oracle AI Vector Search and LiteLLM.'
    "$CT_PY" "$SCRIPT_DIR/lib/configure.py" mem0-settings
  fi
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" mem0-hooks
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" status mem0_install configured
}
configure_headroom() {
  CT_STAGE=headroom
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" direct-provider
  if [ -f "$HOME/.headroom/deploy/codex-toolkit/manifest.json" ]; then
    "$CT_ROOT/bin/headroom" install remove --profile codex-toolkit
  fi
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" status headroom_runtime mcp-only
}
install_plugins() {
  CT_STAGE=plugins
  note 'Installing Superpowers from the OpenAI curated marketplace.'
  ct_plugin_status=pending-login
  if "$CT_CODEX" login status >/dev/null 2>&1 || {
    note 'ChatGPT login is required before installing Superpowers.'
    test -t 0 && test -t 1 && "$CT_CODEX" login
  }; then
    ct_plugin_status=failed
    if "$CT_CODEX" plugin add superpowers@openai-curated-remote; then
      ct_plugin_status=installed
    fi
  fi
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" status superpowers_install "$ct_plugin_status"
  if [ "$ct_plugin_status" != installed ]; then
    CT_FAILURES=$((CT_FAILURES + 1))
    printf '%s\n' \
      "Superpowers is $ct_plugin_status; remaining MCP checks will still run." \
      'Complete ChatGPT login: codex login (headless: codex login --device-auth).' \
      'Then retry: codex plugin add superpowers@openai-curated-remote' \
      'Workspace plugin approval, if required, must be granted by your administrator.' >&2
  fi
  if [ -n "${CT_AGY:-}" ]; then
    note 'Installing Superpowers for Antigravity from the partner marketplace.'
    ct_agy_plugin_status=pending-login
    if ct_agy_plugins=$("$CT_AGY" plugin list --json 2>/dev/null) \
      && printf '%s\n' "$ct_agy_plugins" | "$CT_PY" -c 'import json, sys; data = json.load(sys.stdin); items = data if isinstance(data, list) else data.get("plugins", data.get("installed", [])); sys.exit(0 if any(isinstance(p, dict) and p.get("name") == "superpowers" for p in items) else 1)' 2>/dev/null; then
      ct_agy_plugin_status=installed
    elif "$CT_AGY" plugin install superpowers@antigravity-plugins-partners 2>/dev/null \
      || "$CT_AGY" plugin install https://github.com/obra/superpowers; then
      ct_agy_plugin_status=installed
      "$CT_PY" "$SCRIPT_DIR/lib/configure.py" status agy_superpowers_owned true
    fi
    "$CT_PY" "$SCRIPT_DIR/lib/configure.py" status agy_superpowers_install "$ct_agy_plugin_status"
    if [ "$ct_agy_plugin_status" != installed ]; then
      printf '%s\n' \
        "Antigravity Superpowers is $ct_agy_plugin_status; codex-toolkit plugin remains active." \
        'Sign in with agy and retry: agy plugin install superpowers@antigravity-plugins-partners' >&2
    fi
  fi
}
finish() {
  CT_STAGE=verification
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" validate
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" doctor
  "$CT_PY" "$SCRIPT_DIR/lib/configure.py" final-status
  "$CT_CODEX" mcp list
  if [ -n "${CT_AGY:-}" ] && [ -x "$CT_AGY" ] && [ -d "$HOME/.gemini/config/plugins/codex-toolkit" ]; then
    "$CT_AGY" plugin validate "$HOME/.gemini/config/plugins/codex-toolkit"
  fi
  if [ "$CT_FAILURES" -gt 0 ]; then
    printf 'Partial setup: %s stage(s) incomplete. Follow the reported recovery commands or rerun bash setup.sh --update.\n' "$CT_FAILURES" >&2
    exit 1
  fi
  note 'Install/configuration pass finished. The MCP status above is the final setup check.'
  printf '%s\n' \
    'Open a new terminal (or restart VS Code / Antigravity). Login status: codex login status' \
    'Run codex or agy and start a new thread; Mem0 is available through /mcp.' \
    'Review and trust the Mem0 SessionStart/Stop/SessionEnd hooks in Codex /hooks; Antigravity loads plugin hooks automatically.' \
    'MCP visibility: /mcp. Connection test: ~/.codex/toolkit/bin/codex-doctor' \
    'Update later: bash ~/.codex/toolkit/bundle/update.sh'
}
