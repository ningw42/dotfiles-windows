"""Generate release-matched Moshi hooks in a scratch profile; never run install in HOME."""

import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import tomllib
import uuid


TARGETS = 'claude,codex,copilot,opencode,pi'
CLAUDE_PLUGIN = '.claude/moshi-plugin'
CLAUDE_SETTINGS = '.claude/settings.json'
CODEX_HOOKS = '.codex/hooks.json'
CODEX_CONFIG = '.codex/config.toml'
SHARED = (CLAUDE_SETTINGS, CODEX_HOOKS, CODEX_CONFIG)
RECEIPT = '.local/share/chezmoi-moshi/hook-receipt.json'
SKILLS = (
    '.claude/skills/moshi-visuals/SKILL.md',
    '.codex/skills/moshi-visuals/SKILL.md',
)
OUTPUTS = (
    '.pi/agent/extensions/moshi-hooks.ts',
    '.config/opencode/plugins/moshi-hooks.ts',
    '.config/opencode/plugins/moshi-hooks-tui/tui.js',
    '.copilot/hooks/moshi-hooks.json',
    f'{CLAUDE_PLUGIN}/.claude-plugin/plugin.json',
    f'{CLAUDE_PLUGIN}/hooks/register.ts',
    f'{CLAUDE_PLUGIN}/hooks/hooks.json',
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_path(root, relative):
    """Only plain files below real directories; don't publish through junctions."""
    path = root
    for part in Path(relative).parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        redirected = getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        wanted = stat.S_ISREG if path == root / relative else stat.S_ISDIR
        require(not redirected and wanted(info.st_mode), f'Unexpected file type: {path}')
    return path


def generate(exe, stage, targets=TARGETS):
    require(isinstance(targets, str) and bool(targets.strip()), 'Moshi install targets must be a nonblank string')
    # Never inherit agent overrides, tokens, the real named pipe, or a PATH from
    # which the installer might discover and act on an already-running Codex.
    env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT') if k in os.environ}
    subdirs = {
        'USERPROFILE': '.', 'HOME': '.', 'APPDATA': 'roaming', 'LOCALAPPDATA': 'local',
        'TEMP': 'tmp', 'TMP': 'tmp', 'XDG_CONFIG_HOME': '.config', 'XDG_STATE_HOME': 'state',
        'XDG_DATA_HOME': 'data', 'MOSHI_STATE_DIR': 'moshi-state', 'MOSHI_CONFIG_DIR': 'moshi-config',
        'MOSHI_HOOK_CONFIG_DIR': 'moshi-config',
    }
    for key, subdir in subdirs.items():
        directory = stage / subdir
        directory.mkdir(exist_ok=True)
        env[key] = str(directory)
    env.update(PATH=str(Path(env['SystemRoot']) / 'System32'), MOSHI_HOOK_SKIP_FIRST_RUN='1',
               MOSHI_SOCKET_PATH=rf'\\.\pipe\chezmoi-moshi-{uuid.uuid4().hex}')
    # Include the inline-visual skills, but don't migrate or start a Codex daemon.
    (stage / CODEX_CONFIG).parent.mkdir(exist_ok=True)
    (stage / CODEX_CONFIG).write_text('[features]\ndaemon_auto_start = false\n', encoding='utf-8')
    (stage / 'moshi-config/config.toml').write_text('[gateway]\ninline_visuals = true\n', encoding='utf-8')
    subprocess.run([exe, 'install', '--target', targets], cwd=stage, env=env,
                   stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=60)


def reject_json_constant(value):
    raise ValueError(f'Not a JSON value: {value}')


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), 'duplicate field in a shared hook declaration')
    return fields


def validate(stage, hooks):
    # New companion files or declaration changes need review; don't partially
    # install an upgrade or silently drop a new component of its integration.
    files = {
        path.relative_to(stage).as_posix()
        for agent in ('.agents', '.pi', '.claude', '.codex', '.copilot', '.config/opencode')
        for path in (stage / agent).rglob('*')
        if path.is_symlink() or not path.is_dir()
    }
    expected_files = {*SHARED, *OUTPUTS, *SKILLS}
    require(files == expected_files, f'Moshi changed generated files: {sorted(files ^ expected_files)}')
    contents = {key: check_path(stage, key).read_bytes() for key in files}
    expected = {
        CLAUDE_SETTINGS: {'env': {'CLAUDE_CODE_PLUGIN_DIRS': str(stage / CLAUDE_PLUGIN)}, 'hooks': hooks['claude']},
        CODEX_HOOKS: {'hooks': hooks['codex']},
        CODEX_CONFIG: {'features': {'daemon_auto_start': False, 'hooks': True}},
    }
    for key, data in contents.items():
        # Verbatim outputs belong to the Moshi release: check encoding/syntax,
        # not JS identifiers or plugin schemas that chezmoi never reconstructs.
        try:
            text = data.decode('utf-8')
            if key == CODEX_CONFIG:
                value = tomllib.loads(text)
            elif key.endswith('.json'):
                value = json.loads(text, parse_constant=reject_json_constant,
                                   object_pairs_hook=unique_fields if key in expected else None)
            else:
                continue
            if key in expected:
                # Comparing serialized values also distinguishes booleans from 0/1.
                require(json.dumps(value, sort_keys=True) == json.dumps(expected[key], sort_keys=True),
                        'review the hook declarations.')
        except (ValueError, TypeError) as error:
            raise ValueError(f'Unexpected Moshi {key}: {error}') from error
    return {key: contents[key] for key in OUTPUTS}


def replace_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(f.name)
    try:
        with f:
            f.write(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def publish(home, files):
    receipt = check_path(home, RECEIPT)
    previous = {}
    if receipt.exists():
        state = json.loads(receipt.read_bytes())
        require(isinstance(state, dict) and state.get('schema') == 1 and isinstance(state.get('files'), dict)
                and set(state['files']) <= set(OUTPUTS), f'Unrecognized Moshi receipt: {receipt}')
        previous = state['files']
    pending = {}
    digests = {key: hashlib.sha256(data).hexdigest() for key, data in files.items()}
    for key, data in files.items():
        path = check_path(home, key)
        if path.exists():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest == digests[key]:  # also safely adopts identical upstream installs
                continue
            require(digest == previous.get(key), f'Refusing to overwrite modified or unowned file: {path}')
        pending[path] = data
    for path, data in pending.items():
        replace_file(path, data)
    if previous != digests:
        replace_file(receipt, (json.dumps({'schema': 1, 'files': digests}, indent=2) + '\n').encode())


def main(stream):
    request = json.loads(base64.b64decode(stream.read().strip(), validate=True))
    with tempfile.TemporaryDirectory(prefix='chezmoi-moshi-') as name:
        stage = Path(name)
        generate(Path(request['exe']), stage)
        publish(Path(request['home']), validate(stage, request['hooks']))


if __name__ == '__main__':
    try:
        main(sys.stdin.buffer)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'Moshi hooks: {error}')
